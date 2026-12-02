"""TV Caster: entry point. The code lives in caster/*; its names are re-exported here (server.X) for tools and tests.
Shared state that gets reassigned (current_session_id) is only in caster.state: use state.current_session_id."""
import ast
import base64
import concurrent.futures
import glob
import hashlib
import html
import http.cookiejar
import http.server
import json
import os
import re
import socket
import socketserver
import struct
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
import shutil
from extractors.tools import VENV_DIR, YT_DLP_BIN, NODE_BIN, YT_DLP_BASE
from extractors.net import DNS_CACHE, get_clean_ip, _orig_getaddrinfo, _custom_getaddrinfo, curl_fetch, curl_fetch_bytes, resolve_redirects, DL_HEADERS
from extractors.youtube import _ytdlp_cache, ytdlp_streams, _ytdlp_streams
from extractors.facebook import _fb_cache, _fb_cache_lock, is_facebook, extract_facebook
from extractors.vk import extract_vk
from extractors.lsm import _lsm_sessions, is_replay_lsm, extract_replay_lsm, select_lsm_video_url, select_lsm_audio_url, generate_lsm_master_playlist
from extractors.nextembed import is_nextembed, _ep_num, nextembed_data, nextembed_structure, nextembed_resolve, parse_master, media_segments
from extractors.kinogo import extract_kinogo, IMDB_RE, _kinogo_url_cache, _kinogo_url_lock, resolve_kinogo_url, kinogo_fallback_url, _kinogo_title_cache, _kinozed_url_cache, _kinozed_url_lock, resolve_kinozed_url, is_blocked_site, is_kinogo
from extractors.net import urlopen_fast, fetch_page
from extractors.rezka import REZKA_URL_RE, is_rezka, rezka_episode_id, rezka_target_url, rezka_structure, extract_rezka
from extractors.mover import is_mover, extract_mover
from extractors.liveball import is_liveball, extract_liveball, is_liveball_home, liveball_match_url, liveball_matches
from extractors.sportacentrs import is_sportacentrs, extract_sportacentrs
from extractors.seasonvar import is_seasonvar, seasonvar_structure
from caster import state, local_media, history, tv

for _m in (state, local_media, history, tv,):
    globals().update({k: v for k, v in vars(_m).items() if not k.startswith("__") and k != "current_session_id"})


def inspect_local_file(path):
    """Return inspect metadata for a local file."""
    resolved = resolve_local_path(path)
    if not resolved:
        raise Exception(f"Файл не найден на ноутбуке: {path}")
    base_name = os.path.basename(resolved)
    dur = 0.0
    audio_tracks = []
    try:
        dur, audio_tracks = probe_local_media(resolved)
    except Exception:
        pass
    speeds = ["0.75x", "1.0x", "1.25x", "1.5x", "2.0x"]
    thumb = get_or_generate_local_thumb(resolved, dur)
    res = {
        "ok": True,
        "title": base_name,
        "kind": "movie",
        "is_local": True,
        "local_path": resolved,
        "duration": dur,
        "thumb": thumb,
        "seasons": [],
        "translations": [],
        "audio_tracks": audio_tracks,
        "qualities": ["Оригинал"],
        "speeds": speeds,
    }
    _cache_put(_inspect_cache, resolved, res)
    _cache_put(_inspect_cache, path, res)
    hist_items = build_tv_history_payload()
    matched_hist = next((it for it in hist_items if it.get("url") in (resolved, path)), None)
    if matched_hist:
        res["last_watched"] = {
            "episode": None,
            "position": matched_hist.get("position", 0),
            "duration": matched_hist.get("duration", dur),
            "progress_pct": matched_hist.get("progress_pct", 0),
            "completed": matched_hist.get("completed", False),
            "translation_id": None,
            "translation_title": None,
        }
        res["watched_episodes"] = {}
    else:
        res["last_watched"] = None
        res["watched_episodes"] = {}
    _notify_tv_listeners()
    return res

# ---------------- nextembed player (kinogohd.online and similar) ----------------
def normalize_url(url):
    """An IMDb id or imdb.com link becomes the player link; local file path resolved; anything else is left alone."""
    url = (url or "").strip()
    local_path = resolve_local_path(url)
    if local_path:
        return local_path
    if not url.startswith("http") or "imdb.com" in url:
        m = IMDB_RE.search(url)
        if m and (url.startswith("tt") or "imdb.com" in url):
            return f"https://api.nextembed.ws/embed/imdb/{m.group(1)}"
    if "kinopoisk.ru" in url:
        m_kp = re.search(r'/(?:film|series)/(\d+)', url)
        if m_kp:
            return f"https://api.nextembed.ws/embed/kp/{m_kp.group(1)}"
    if any(k in url for k in ("kinozed", "balabolka", "alloha")):
        res = resolve_kinozed_url(url)
        if res and res != url:
            return res
    if "kinogo" in url and "api.nextembed.ws" not in url and "api.kinogram.best" not in url and "kinogo-hd" not in url and "moy.su" not in url:
        res = resolve_kinogo_url(url)
        if res and res != url:
            return res
    return url

def search_titles(query):
    """Title search: searches local videos on the laptop first, then IMDb suggestions."""
    q = (query or "").strip().lower()
    if len(q) < 2:
        return []
    local_matches = search_local_videos(q)
    out = list(local_matches)
    try:
        req = urllib.request.Request(f"https://v2.sg.media-imdb.com/suggestion/x/{urllib.parse.quote(q, safe='')}.json",
                                     headers={"User-Agent": "Mozilla/5.0"})
        with urlopen_fast(req, connect_timeout=4, read_timeout=6) as r:
            data = json.loads(r.read().decode("utf-8", errors="ignore"))
        kinds = {"tvSeries": "сериал", "tvMiniSeries": "мини-сериал", "movie": "фильм", "tvMovie": "фильм"}
        for x in data.get("d", []):
            if x.get("id", "").startswith("tt") and x.get("qid") in kinds:
                out.append({"id": x["id"], "title": x.get("l", ""), "year": x.get("y"), "type": kinds[x["qid"]],
                            "cast": x.get("s", ""), "image": (x.get("i") or {}).get("imageUrl", ""), "is_local": False})
    except Exception:
        pass
    return out[:10]

def fetch_segment(u, headers, procs, cancel_event):
    host = urllib.parse.urlparse(u).hostname
    ip = get_clean_ip(host)
    cmd = ["curl", "-k", "-s", "--connect-timeout", "5", "--max-time", "30", "-y", "5", "-Y", "100000"]
    for k, v in headers.items():
        cmd += ["-H", f"{k}: {v}"]
    if ip:
        cmd += ["--resolve", f"{host}:443:{ip}"]
    cmd.append(u)
    for _ in range(4):
        if cancel_event.is_set():
            return b""
        try:
            rc, out = run_tracked(cmd, procs, 35)
            if rc == 0 and out:
                return out
        except Exception:
            pass
        time.sleep(0.2)
    return b""

def download_segments(urls, dest, headers, info, on_segment, workers=12):
    """Fetch segments in parallel, write them to dest in playlist order."""
    cancel_event, procs = info["cancel_event"], info["procs"]
    results, nxt, written = {}, 0, 0
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as ex, open(dest, "wb") as out:
        pending = {ex.submit(fetch_segment, urls[i], headers, procs, cancel_event): i for i in range(min(workers * 2, len(urls)))}
        queued = len(pending)
        while pending and not cancel_event.is_set():
            done, _ = concurrent.futures.wait(pending, return_when=concurrent.futures.FIRST_COMPLETED)
            for fut in done:
                idx = pending.pop(fut)
                results[idx] = fut.result()
                if queued < len(urls):
                    pending[ex.submit(fetch_segment, urls[queued], headers, procs, cancel_event)] = queued
                    queued += 1
            while nxt in results:
                chunk = results.pop(nxt)
                if not chunk and not cancel_event.is_set():
                    raise Exception(f"timed out: segment {nxt + 1} of {len(urls)} failed")
                out.write(chunk)
                written += len(chunk)
                nxt += 1
                on_segment(len(chunk))
    return written

def download_nextembed(session_id, title, master_url, track, quality="720p", speed="1.0x", referer="https://api.nextembed.ws/"):
    """Video + chosen audio track come as separate HLS streams: download both, merge, convert, cast."""
    info = active_sessions.get(session_id)
    if not info:
        return
    cancel_event = info["cancel_event"]
    vpath = os.path.join(CACHE_DIR, f"temp_{session_id}.v.ts")
    apath = os.path.join(CACHE_DIR, f"temp_{session_id}.a.ts")
    headers = {"User-Agent": "Mozilla/5.0", "Referer": referer}
    errors = []
    try:
        if session_id == state.current_session_id:
            app_state.update(status="downloading", stage="download", status_text="Загружаю видео", title=title, download_progress=0)
        master = curl_fetch(master_url, headers, max_time=15)
        variants, audios = parse_master(master, master_url)
        if not variants:
            raise Exception("No TS segments found in playlist")
        want = int(re.sub(r"\D", "", quality) or 720)
        below = sorted([v for v in variants if v[0] <= want], reverse=True)
        height, vurl = below[0] if below else min(variants)
        aurl = audios[track][1] if audios and track < len(audios) else (audios[0][1] if audios else None)
        phase(session_id, f"master parsed: {height}p, audio {track}")

        vsegs = media_segments(vurl, headers)
        asegs = media_segments(aurl, headers) if aurl else []
        total, done_n, got = len(vsegs) + len(asegs), [0], [0]
        start_time, lock = time.time(), threading.Lock()

        def on_segment(n):
            with lock:
                done_n[0] += 1
                got[0] += n
                if session_id == state.current_session_id:
                    dur = max(time.time() - start_time, 0.1)
                    app_state["download_progress"] = min(99, int(done_n[0] * 100 / total))
                    app_state["download_speed"] = f"{got[0] / 1048576 / dur:.1f} MB/s"
                    app_state["total_size"] = f"{got[0] / 1048576:.0f} MB"

        def run(urls, dest):
            try:
                download_segments(urls, dest, headers, info, on_segment)
            except Exception as e:
                errors.append(e)
                cancel_event.set()  # stop the sibling download too
        threads = [threading.Thread(target=run, args=(vsegs, vpath), daemon=True)]
        if asegs:
            threads.append(threading.Thread(target=run, args=(asegs, apath), daemon=True))
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        if errors:
            raise errors[0]
        if cancel_event.is_set():
            return
        phase(session_id, "segments downloaded")

        if session_id == state.current_session_id:
            app_state.update(status="remuxing", stage="convert", status_text="Склеиваю видео и звук", download_progress=100)
        plain = speed in ("1.0x", "1.0", "1") and (not asegs or all(x["codec"] in SAFE_AUDIO for x in probe_streams(path=apath) if x["type"] == "Audio"))
        ff = get_ffmpeg()
        maps = ["-map", "0:v:0"] + (["-map", "1:a:0"] if asegs else [])
        inputs = ["-i", vpath] + (["-i", apath] if asegs else [])
        if plain:
            # video + AAC audio: merge straight into the TV format in one pass
            out_ts = os.path.join(CACHE_DIR, f"temp_{session_id}.ts")
            proc = subprocess.run([ff, "-y"] + inputs + maps + ["-c", "copy", "-f", "mpegts", out_ts], capture_output=True, timeout=900)
            if proc.returncode != 0 or not os.path.exists(out_ts) or os.path.getsize(out_ts) == 0:
                tail = proc.stderr.decode("utf-8", errors="ignore").strip().splitlines()[-1:] or [""]
                raise Exception("FFmpeg merge failed: " + tail[0])
            os.replace(out_ts, info["file"])
            for part in (vpath, apath):
                try:
                    os.remove(part)
                except OSError:
                    pass
            info["active"] = False
            if cancel_event.is_set():
                return
            phase(session_id, "merged to ts")
            tv_cast_url(f"http://{LOCAL_IP}:{SERVER_PORT}/stream.ts?v={session_id}", title)
            if session_id == state.current_session_id:
                app_state.update(status="playing", stage="tv", status_text="Играет на ТВ")
            return
        src = os.path.join(CACHE_DIR, f"temp_{session_id}.mkv")
        proc = subprocess.run([ff, "-y"] + inputs + maps + ["-c", "copy", "-f", "matroska", src], capture_output=True, timeout=900)
        if proc.returncode != 0:
            tail = proc.stderr.decode("utf-8", errors="ignore").strip().splitlines()[-1:] or [""]
            raise Exception("FFmpeg merge failed: " + tail[0])
        for part in (vpath, apath):
            try:
                os.remove(part)
            except OSError:
                pass
        info["src_mp4"], info["speed"] = src, speed
        finish_mp4(session_id, title, src, speed, 0)
    except Exception as e:
        info["active"] = False
        if errors and not isinstance(e, type(errors[0])):
            e = errors[0]
        set_error(session_id, e)

_series_cache = {}

def series_episodes(url, info=None):
    """Flat ordered list of episode ids for a Kinogo series page (cached 10 min)."""
    now = time.time()
    cached = _series_cache.get(url)
    if cached and now - cached[0] < 600:
        return cached[1]
    try:
        info = info or (nextembed_structure(url) if is_nextembed(url) else extract_kinogo(url, mode="info") if is_kinogo(url) else seasonvar_structure(url) if is_seasonvar(url) else rezka_structure(url))
        eps = [e["id"] for sn in info.get("seasons", []) for e in sn["episodes"]]
    except Exception:
        eps = []
    _series_cache[url] = (now if eps else now - 540, eps)  # retry failures after a minute
    return eps

def neighbor_episode(url, episode, delta):
    """(url, episode) of the previous/next episode, or None."""
    if is_local_file(url):
        target = neighbor_local_video(url, delta)
        return (target, None) if target else None
    if episode and (is_kinogo(url) or is_rezka(url) or is_nextembed(url) or is_seasonvar(url)):
        eps = series_episodes(url)
        if episode in eps:
            i = eps.index(episode) + delta
            if 0 <= i < len(eps):
                return url, eps[i]
        return None
    target = shift_episode_url(url, delta)
    return (target, None) if target else None

def kinogo_extract_fresh(page_url, url, **kw):
    """extract_kinogo(url); if the cached cinemar link expired (it carries a token), re-read the kinogo page once
    for a fresh link. Returns (url actually used, data)."""
    try:
        return url, extract_kinogo(url, **kw)
    except Exception:
        if "kinogo" not in page_url:
            raise
        with _kinogo_url_lock:
            _kinogo_url_cache.pop(page_url, None)
        fresh = resolve_kinogo_url(page_url)
        if fresh in (url, page_url) or not is_kinogo(fresh):
            raise
        return fresh, extract_kinogo(fresh, **kw)


def kinogo_title(page_url, title):
    """The cinemar player has no title ('Kinogo Media ...'): use the kinogo page's."""
    if title.startswith("Kinogo Media") and _kinogo_title_cache.get(page_url):
        return _kinogo_title_cache[page_url] + title[len("Kinogo Media"):]
    return title


def inspect_url(url):
    local_path = resolve_local_path(url)
    if local_path:
        return inspect_local_file(local_path)
    page_url = url
    url = normalize_url(url)
    if is_blocked_site(url):
        raise Exception("cloudflare: page is behind a bot check")
    speeds = ["0.75x", "1.0x", "1.25x", "1.5x", "2.0x"]
    if is_nextembed(url):
        data = nextembed_structure(url)
        if data["kind"] == "series":
            series_episodes(url, info=data)
        res = {"ok": True, "title": data["title"], "kind": data["kind"], "seasons": data["seasons"],
               "translations": data["translations"], "qualities": ["720p", "360p"], "speeds": speeds,
               "thumb": data.get("thumb") or ""}
    elif is_seasonvar(url):
        data = seasonvar_structure(url)
        series_episodes(url, info=data)
        res = {"ok": True, "title": data["title"], "kind": "series", "seasons": data["seasons"],
               "translations": data["translations"], "qualities": data["qualities"], "speeds": speeds, "thumb": data["thumb"]}
    elif "kinogo" in url or "cinemar.cc" in url:
        url, data = kinogo_extract_fresh(page_url, url, mode="info")
        if data.get("kind") == "series":
            series_episodes(url, info=data)
        res = {
            "ok": True,
            "title": kinogo_title(page_url, data.get("title", "Kinogo Media")),
            "kind": data.get("kind", "movie"),
            "seasons": data.get("seasons", []),
            "translations": data.get("translations", []),
            "qualities": ["1080p", "720p", "480p", "360p"],
            "speeds": speeds
        }
    elif is_rezka(url) and REZKA_URL_RE.match(url):
        data = rezka_structure(url)
        series_episodes(url, info=data)
        res = {
            "ok": True, "title": data["title"], "kind": "series", "seasons": data["seasons"],
            "translations": data.get("translations", []),
            "qualities": ["1080p", "720p", "480p", "360p"], "speeds": speeds,
        }
    elif "tulsa-king.net" in url or "rezka" in url:
        title, chosen, qualities = extract_rezka(url)
        res = {
            "ok": True,
            "title": title,
            "seasons": [],
            "translations": [],
            "qualities": ["1080p", "720p", "480p", "360p"],
            "speeds": speeds
        }
    elif is_replay_lsm(url):
        data = extract_replay_lsm(url)
        res = {
            "ok": True,
            "title": data.get("title", "LSM Replay"),
            "kind": "live" if data.get("is_live") else "movie",
            "seasons": [],
            "translations": data.get("translations", []),
            "qualities": data.get("qualities", ["1080p", "720p", "540p", "360p", "240p"]),
            "speeds": speeds,
            "selected_translation": data.get("selected_translation"),
        }
    elif is_mover(url):
        title, stream_url, qualities, dur, thumb = extract_mover(url)
        res = {
            "ok": True,
            "title": title,
            "kind": "movie",
            "seasons": [],
            "translations": [],
            "qualities": qualities,
            "speeds": speeds,
            "duration": dur,
            "thumb": thumb,
        }
    elif is_liveball_home(url):
        matches = liveball_matches(url)
        if not matches:
            raise Exception("liveball: no running or upcoming matches on this page")
        res = {"ok": True, "title": "LiveBall: матчи", "kind": "series", "translations": [], "qualities": ["720p"], "speeds": speeds,
               "seasons": [{"id": "s01", "title": "Матчи", "episodes": [{"id": m["id"], "title": m["title"], "translations": []} for m in matches]}]}
    elif is_liveball(url):
        data = extract_liveball(url)
        res = {"ok": True, "title": data["title"], "kind": "live", "seasons": [], "translations": [],
               "qualities": ["720p"], "speeds": speeds}
    elif is_sportacentrs(url):
        data = extract_sportacentrs(url)
        res = {
            "ok": True,
            "title": data.get("title", "Sportacentrs TV"),
            "kind": data.get("kind", "live"),
            "seasons": [],
            "translations": [],
            "qualities": data.get("qualities", ["720p", "540p", "270p"]),
            "speeds": speeds,
            "thumb": data.get("thumb"),
        }
    elif is_facebook(url):
        data = extract_facebook(url)
        res = {
            "ok": True,
            "title": data["title"],
            "kind": "live" if data.get("is_live") else "movie",
            "seasons": [],
            "translations": [],
            "qualities": ["720p", "360p", "144p"],
            "speeds": speeds,
            "duration": data.get("duration", 0),
            "thumb": data.get("thumb", ""),
        }
    else:
        res = {
            "ok": True,
            "title": "Online Video",
            "seasons": [],
            "translations": [],
            "qualities": ["1080p", "720p", "480p"],
            "speeds": speeds
        }
    _cache_put(_inspect_cache, url, res)
    hist_items = build_tv_history_payload()
    matched_hist = next((it for it in hist_items if it.get("url") in (url, page_url)), None)
    if matched_hist:
        res["last_watched"] = {
            "episode": matched_hist.get("episode"),
            "position": matched_hist.get("position", 0),
            "duration": matched_hist.get("duration", 0),
            "progress_pct": matched_hist.get("progress_pct", 0),
            "completed": matched_hist.get("completed", False),
            "translation_id": matched_hist.get("translation_id"),
            "translation_title": matched_hist.get("translation_title"),
        }
        res["watched_episodes"] = matched_hist.get("watched_episodes", {})
    else:
        res["last_watched"] = None
        res["watched_episodes"] = {}
    _notify_tv_listeners()
    return res

def ensure_media_info_cached(url):
    if not url:
        return
    norm = normalize_url(url)
    if norm in _inspect_cache:
        return
    def _bg():
        time.sleep(2.5)
        if norm in _inspect_cache:
            return
        try:
            inspect_url(norm)
        except Exception:
            pass
    threading.Thread(target=_bg, daemon=True).start()

def apply_speed_to_chunk(chunk_bytes, speed_str):
    if not speed_str or speed_str in ("1.0x", "1.0", "1"):
        return chunk_bytes
    try:
        rate = float(speed_str.replace("x", "").strip())
        if rate == 1.0:
            return chunk_bytes
        ffmpeg_bin = get_ffmpeg()
        pts_factor = round(1.0 / rate, 3)
        cmd = [
            ffmpeg_bin, "-y", "-i", "pipe:0",
            "-filter_complex", f"[0:v]setpts={pts_factor}*PTS[v];[0:a]atempo={rate}[a]",
            "-map", "[v]", "-map", "[a]",
            "-c:v", "libx264", "-preset", "ultrafast", "-crf", "22",
            "-c:a", "aac",
            "-f", "mpegts", "pipe:1"
        ]
        proc = subprocess.run(cmd, input=chunk_bytes, capture_output=True, timeout=12)
        if proc.returncode == 0 and len(proc.stdout) > 0:
            return proc.stdout
    except Exception as e:
        print("Speed transform error:", e)
    return chunk_bytes

SAFE_AUDIO = {"aac", "mp3"}  # codecs the TV is known to play

def probe_duration(path=None, data=None):
    """Return media duration in seconds by parsing `ffmpeg -i` output."""
    ff = get_ffmpeg()
    try:
        if path:
            proc = subprocess.run([ff, "-hide_banner", "-i", path], capture_output=True, timeout=15)
        else:
            proc = subprocess.run([ff, "-hide_banner", "-i", "pipe:0"], input=data, capture_output=True, timeout=15)
        err = proc.stderr.decode("utf-8", errors="ignore")
        m = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", err)
        if m:
            return int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))
    except Exception:
        pass
    return 0.0

def probe_streams(path=None, data=None):
    """Return [{index, type, codec, lang}] by parsing `ffmpeg -i` output."""
    ff = get_ffmpeg()
    try:
        if path:
            proc = subprocess.run([ff, "-hide_banner", "-i", path], capture_output=True, timeout=30)
        else:
            proc = subprocess.run([ff, "-hide_banner", "-i", "pipe:0"], input=data, capture_output=True, timeout=30)
        err = proc.stderr.decode("utf-8", errors="ignore")
    except Exception as e:
        print("Probe error:", e)
        return []
    streams = []
    for m in re.finditer(r'Stream #0:(\d+)(?:\[[^\]]*\])?(?:\((\w+)\))?: (Video|Audio|Subtitle): (\w+)', err):
        streams.append({"index": int(m.group(1)), "lang": m.group(2) or "", "type": m.group(3), "codec": m.group(4).lower()})
    return streams

def fix_audio_chunk(chunk):
    """Re-encode the audio of one TS chunk to AAC stereo, keeping the video untouched."""
    try:
        cmd = [get_ffmpeg(), "-y", "-i", "pipe:0", "-map", "0:v?", "-map", "0:a:0?",
               "-c:v", "copy", "-c:a", "aac", "-ac", "2", "-b:a", "192k",
               "-copyts", "-f", "mpegts", "pipe:1"]
        proc = subprocess.run(cmd, input=chunk, capture_output=True, timeout=30)
        if proc.returncode == 0 and proc.stdout:
            return proc.stdout
    except Exception as e:
        print("Audio fix error:", e)
    return chunk

def download_and_stream_hls(session_id, title, hls_url, extra_headers=None, speed="1.0x", quality="720p"):
    global app_state
    session_info = active_sessions.get(session_id)
    if not session_info:
        return
    cancel_event = session_info["cancel_event"]
    session_file = session_info["file"]

    try:
        req_headers = {"User-Agent": "Mozilla/5.0"}
        if extra_headers:
            req_headers.update(extra_headers)

        # 1. Resolve direct storage server URL through all 302/307 redirects
        phase(session_id, "hls thread started")
        direct_hls_url = resolve_redirects(hls_url, req_headers)
        phase(session_id, "redirects resolved")
        if cancel_event.is_set():
            return

        # 2. Fetch playlist text
        m3u8_body = curl_fetch(direct_hls_url, req_headers, max_time=8)
        phase(session_id, "playlist fetched")

        # 3. Check if this is a Master playlist pointing to variant streams
        has_sub_playlists = any(".m3u8" in l and not l.strip().startswith("#") for l in m3u8_body.splitlines())
        has_ts = any(".ts" in l and not l.strip().startswith("#") for l in m3u8_body.splitlines())

        if has_sub_playlists and not has_ts:
            variant_lines = [l.strip() for l in m3u8_body.splitlines() if ".m3u8" in l and not l.strip().startswith("#")]
            q_num = quality.replace("p", "") if quality else "720"
            chosen_var = None
            for vl in variant_lines:
                if q_num in vl:
                    chosen_var = vl
                    break
            if not chosen_var:
                for vl in variant_lines:
                    if "720" in vl:
                        chosen_var = vl
                        break
            if not chosen_var and variant_lines:
                chosen_var = variant_lines[0]

            if chosen_var:
                var_url = chosen_var if chosen_var.startswith("http") else urllib.parse.urljoin(direct_hls_url, chosen_var)
                direct_hls_url = resolve_redirects(var_url, req_headers)
                m3u8_body = curl_fetch(direct_hls_url, req_headers, max_time=8)

        if cancel_event.is_set():
            return

        base_dir = direct_hls_url.rsplit('/', 1)[0] + '/'
        segments = [l.strip() for l in m3u8_body.splitlines() if '.ts' in l and not l.strip().startswith('#')]

        if not segments:
            session_info["active"] = False
            raise Exception("No TS segments found in playlist")

        if session_id == state.current_session_id:
            app_state["status"] = "downloading"
            app_state["stage"] = "download"
            app_state["status_text"] = "Загружаю видео"
            app_state["title"] = title
            app_state["download_progress"] = 0
            app_state["total_size"] = f"{len(segments)} segments"

        cast_triggered = False
        local_stream_url = f"http://{LOCAL_IP}:{SERVER_PORT}/stream.ts?v={session_id}"

        parsed_base = urllib.parse.urlparse(base_dir)
        base_ip = get_clean_ip(parsed_base.hostname)

        def fetch_seg(seg_name):
            seg_clean = seg_name.lstrip('./')
            u = seg_clean if seg_clean.startswith('http') else base_dir + seg_clean
            # abort stalled connections quickly (<100 KB/s for 5 s) so one slow segment cannot block the ordered writer
            cmd = ["curl", "-k", "-s", "--connect-timeout", "5", "--max-time", "30", "-y", "5", "-Y", "100000"]
            for k, v in req_headers.items():
                cmd.extend(["-H", f"{k}: {v}"])
            parsed_u = urllib.parse.urlparse(u)
            u_ip = base_ip if parsed_u.hostname == parsed_base.hostname else get_clean_ip(parsed_u.hostname)
            if u_ip:
                cmd.extend(["--resolve", f"{parsed_u.hostname}:443:{u_ip}"])
            cmd.append(u)

            for _ in range(4):
                if cancel_event.is_set():
                    return b""
                try:
                    rc, out = run_tracked(cmd, session_info["procs"], 35)
                    if rc == 0 and len(out) > 0:
                        return out
                except Exception:
                    pass
                time.sleep(0.2)
            return b""

        needs_audio_fix = False
        max_workers = 16
        buffer_dict = {}
        next_to_write = 0
        total_bytes = 0
        start_time = time.time()

        with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as executor, open(session_file, "wb") as out_f:
            future_to_idx = {
                executor.submit(fetch_seg, segments[i]): i
                for i in range(min(max_workers * 2, len(segments)))
            }
            queued_idx = len(future_to_idx)

            while future_to_idx and not cancel_event.is_set():
                done, _ = concurrent.futures.wait(future_to_idx, return_when=concurrent.futures.FIRST_COMPLETED)
                for fut in done:
                    idx = future_to_idx.pop(fut)
                    data = fut.result()
                    buffer_dict[idx] = data

                    if queued_idx < len(segments):
                        future_to_idx[executor.submit(fetch_seg, segments[queued_idx])] = queued_idx
                        queued_idx += 1

                while next_to_write in buffer_dict:
                    chunk = buffer_dict.pop(next_to_write)
                    if next_to_write == 0:
                        if not chunk:
                            raise Exception("timed out: first video segment was not delivered")
                        audio = [x for x in probe_streams(data=chunk[:3_000_000]) if x["type"] == "Audio"]
                        needs_audio_fix = bool(audio) and audio[0]["codec"] not in SAFE_AUDIO
                    if speed and speed != "1.0x":
                        chunk = apply_speed_to_chunk(chunk, speed)
                    elif needs_audio_fix:
                        chunk = fix_audio_chunk(chunk)
                    out_f.write(chunk)
                    out_f.flush()
                    total_bytes += len(chunk)
                    next_to_write += 1

                    # As soon as we have 6 segments (~36 sec buffer), trigger TV playback!
                    if next_to_write == 6 and not cast_triggered and not cancel_event.is_set():
                        cast_triggered = True
                        if session_id == state.current_session_id:
                            app_state["status_text"] = "Играет на ТВ, догружаю"
                            app_state["stage"] = "tv"
                        tv_cast_url(local_stream_url, title)

                    dur = time.time() - start_time
                    spd = (total_bytes / (1024 * 1024)) / dur if dur > 0 else 0
                    pct = int((next_to_write / len(segments)) * 100)
                    if session_id == state.current_session_id:
                        app_state["download_progress"] = pct
                        app_state["download_speed"] = f"{spd:.1f} MB/s"
                        app_state["total_size"] = f"{total_bytes / (1024 * 1024):.1f} MB"

            out_f.flush()

        if cancel_event.is_set():
            return

        session_info["active"] = False
        if not cast_triggered:
            tv_cast_url(local_stream_url, title)

        if session_id == state.current_session_id:
            app_state["status"] = "playing"
            app_state["stage"] = "tv"
            app_state["status_text"] = "Играет на ТВ"
            app_state["download_progress"] = 100

    except Exception as e:
        session_info["active"] = False
        set_error(session_id, e)

def download_and_stream_lsm(session_id, title, video_url, audio_url=None, is_live=True, speed="1.0x", quality="720p"):
    global app_state
    session_info = active_sessions.get(session_id)
    if not session_info:
        return
    cancel_event = session_info["cancel_event"]
    session_file = session_info["file"]
    session_info["active"] = True

    try:
        req_headers = {"User-Agent": "Mozilla/5.0"}
        phase(session_id, "lsm streaming thread started")

        if session_id == state.current_session_id:
            app_state["status"] = "downloading"
            app_state["stage"] = "download"
            app_state["status_text"] = "Подготовка потока LSM"
            app_state["title"] = title
            app_state["download_progress"] = 0

        cast_triggered = False
        local_stream_url = f"http://{LOCAL_IP}:{SERVER_PORT}/stream.ts?v={session_id}"
        shm_dir = "/dev/shm" if os.path.exists("/dev/shm") and os.access("/dev/shm", os.W_OK) else CACHE_DIR

        def parse_sub_playlist(m3u8_txt, base_url):
            segs = []
            seq = 0
            has_end = "#EXT-X-ENDLIST" in m3u8_txt
            for line in m3u8_txt.splitlines():
                line_s = line.strip()
                if line_s.startswith("#EXT-X-MEDIA-SEQUENCE:"):
                    try:
                        seq = int(line_s.split(":", 1)[1])
                    except Exception:
                        pass
                elif line_s.startswith("#") or not line_s:
                    continue
                else:
                    u = line_s if line_s.startswith("http") else urllib.parse.urljoin(base_url, line_s)
                    m = re.search(r"startTime=(\d+)", u)
                    key = m.group(1) if m else str(seq + len(segs))
                    segs.append((key, u))
            return segs, has_end

        def mux_pair(seg_key, v_bytes, a_bytes):
            if not v_bytes:
                return b""
            if not a_bytes:
                return v_bytes
            tmp_v = os.path.join(shm_dir, f"lsm_v_{session_id}_{seg_key}.ts")
            tmp_a = os.path.join(shm_dir, f"lsm_a_{session_id}_{seg_key}.ts")
            try:
                with open(tmp_v, "wb") as fv:
                    fv.write(v_bytes)
                with open(tmp_a, "wb") as fa:
                    fa.write(a_bytes)
                ff = get_ffmpeg()
                cmd = [ff, "-y", "-copyts", "-i", tmp_v, "-copyts", "-i", tmp_a, "-c", "copy", "-f", "mpegts", "pipe:1"]
                proc = subprocess.run(cmd, capture_output=True, timeout=10)
                if proc.returncode == 0 and len(proc.stdout) > 0:
                    return proc.stdout
            except Exception as e:
                print("LSM mux error:", e)
            finally:
                for p in (tmp_v, tmp_a):
                    try:
                        if os.path.exists(p):
                            os.remove(p)
                    except OSError:
                        pass
            return v_bytes

        def fetch_pair(seg_key, v_u, a_u):
            if cancel_event.is_set():
                return b""
            with concurrent.futures.ThreadPoolExecutor(max_workers=2) as ex:
                fut_v = ex.submit(curl_fetch_bytes, v_u, req_headers, 12)
                fut_a = ex.submit(curl_fetch_bytes, a_u, req_headers, 12) if a_u else None
                vb = fut_v.result()
                ab = fut_a.result() if fut_a else None
            return mux_pair(seg_key, vb, ab)

        # Truncate / clean session file
        with open(session_file, "wb"):
            pass

        processed_keys = set()
        total_bytes = 0
        buffered_count = 0
        start_time = time.time()
        consecutive_empty = 0

        with open(session_file, "ab") as out_f:
            v_body = curl_fetch(video_url, req_headers, max_time=8)
            a_body = curl_fetch(audio_url, req_headers, max_time=8) if audio_url else ""
            v_segs, v_has_end = parse_sub_playlist(v_body, video_url)
            a_segs, _ = parse_sub_playlist(a_body, audio_url) if audio_url else ([], False)
            a_dict = dict(a_segs)

            is_live_stream = is_live and not v_has_end

            # In live stream, grab the last 4 segments (~16s buffer)
            # In VOD, start from segment 0
            if is_live_stream and len(v_segs) > 4:
                initial_v_segs = v_segs[-4:]
            else:
                initial_v_segs = v_segs

            for k, vu in initial_v_segs:
                if cancel_event.is_set():
                    return
                au = a_dict.get(k)
                if not au and a_segs:
                    idx = next((i for i, item in enumerate(v_segs) if item[0] == k), None)
                    if idx is not None and idx < len(a_segs):
                        au = a_segs[idx][1]
                chunk = fetch_pair(k, vu, au)
                if chunk:
                    out_f.write(chunk)
                    out_f.flush()
                    total_bytes += len(chunk)
                    buffered_count += 1
                    processed_keys.add(k)

                if buffered_count >= 2 and not cast_triggered and not cancel_event.is_set():
                    cast_triggered = True
                    if session_id == state.current_session_id:
                        status_label = "Играет на ТВ (LSM Tiešraide)" if is_live_stream else "Играет на ТВ (LSM Replay)"
                        app_state.update(status="playing", stage="tv", status_text=status_label)
                    tv_cast_url(local_stream_url, title)

            if not cast_triggered and buffered_count > 0 and not cancel_event.is_set():
                cast_triggered = True
                if session_id == state.current_session_id:
                    status_label = "Играет на ТВ (LSM Tiešraide)" if is_live_stream else "Играет на ТВ (LSM Replay)"
                    app_state.update(status="playing", stage="tv", status_text=status_label)
                tv_cast_url(local_stream_url, title)

            while not cancel_event.is_set():
                if not is_live_stream:
                    remaining = [(k, vu) for k, vu in v_segs if k not in processed_keys]
                    if not remaining:
                        break
                    for k, vu in remaining:
                        if cancel_event.is_set():
                            return
                        au = a_dict.get(k)
                        if not au and a_segs:
                            idx = next((i for i, item in enumerate(v_segs) if item[0] == k), None)
                            if idx is not None and idx < len(a_segs):
                                au = a_segs[idx][1]
                        chunk = fetch_pair(k, vu, au)
                        if chunk:
                            out_f.write(chunk)
                            out_f.flush()
                            total_bytes += len(chunk)
                            buffered_count += 1
                            processed_keys.add(k)
                            dur = time.time() - start_time
                            spd = (total_bytes / (1024 * 1024)) / dur if dur > 0 else 0
                            pct = int((len(processed_keys) / max(1, len(v_segs))) * 100)
                            if session_id == state.current_session_id:
                                app_state["download_progress"] = pct
                                app_state["download_speed"] = f"{spd:.1f} MB/s"
                                app_state["total_size"] = f"{total_bytes / (1024 * 1024):.1f} MB"
                    break

                time.sleep(2.5)
                if cancel_event.is_set():
                    break

                try:
                    v_body = curl_fetch(video_url, req_headers, max_time=6)
                    a_body = curl_fetch(audio_url, req_headers, max_time=6) if audio_url else ""
                    v_segs, v_has_end = parse_sub_playlist(v_body, video_url)
                    a_segs, _ = parse_sub_playlist(a_body, audio_url) if audio_url else ([], False)
                    a_dict = dict(a_segs)
                except Exception:
                    consecutive_empty += 1
                    if consecutive_empty > 10:
                        break
                    continue

                new_segs = [(k, vu) for k, vu in v_segs if k not in processed_keys]
                if not new_segs:
                    consecutive_empty += 1
                    if consecutive_empty > 20 and v_has_end:
                        break
                    continue

                consecutive_empty = 0
                for k, vu in new_segs:
                    if cancel_event.is_set():
                        return
                    au = a_dict.get(k)
                    if not au and a_segs:
                        idx = next((i for i, item in enumerate(v_segs) if item[0] == k), None)
                        if idx is not None and idx < len(a_segs):
                            au = a_segs[idx][1]
                    chunk = fetch_pair(k, vu, au)
                    if chunk:
                        out_f.write(chunk)
                        out_f.flush()
                        total_bytes += len(chunk)
                        buffered_count += 1
                        processed_keys.add(k)

                dur = time.time() - start_time
                spd = (total_bytes / (1024 * 1024)) / dur if dur > 0 else 0
                if session_id == state.current_session_id:
                    app_state["download_speed"] = f"{spd:.1f} MB/s"
                    app_state["total_size"] = f"{total_bytes / (1024 * 1024):.1f} MB"

        session_info["active"] = False
        if session_id == state.current_session_id:
            app_state["status"] = "playing"
            app_state["stage"] = "tv"
            app_state["status_text"] = "Играет на ТВ"
            app_state["download_progress"] = 100

    except Exception as e:
        session_info["active"] = False
        set_error(session_id, e)

def remux_mp4(session_id, src_mp4, session_file, speed, audio_idx):
    """Convert a downloaded MP4 into MPEG-TS the TV can play; fixes unsupported audio on the way."""
    ff = get_ffmpeg()
    streams = probe_streams(path=src_mp4)
    audios = [x for x in streams if x["type"] == "Audio"]
    tracks = [{"n": i, "lang": a_["lang"], "codec": a_["codec"]} for i, a_ in enumerate(audios)]
    if not (0 <= audio_idx < len(audios)):
        audio_idx = 0
    if session_id == state.current_session_id:
        app_state["audio_tracks"] = tracks
        app_state["audio_index"] = audio_idx

    rate = 1.0
    if speed and speed not in ("1.0x", "1.0", "1"):
        rate = float(speed.replace("x", "").strip())
    temp_ts = os.path.join(CACHE_DIR, f"temp_{session_id}.ts")
    size_gb = os.path.getsize(src_mp4) / 1e9

    a_map = ["-map", f"0:a:{audio_idx}"] if audios else []
    if rate != 1.0:
        pts_factor = round(1.0 / rate, 3)
        cmd = [ff, "-y", "-i", src_mp4,
               "-filter_complex", f"[0:v:0]setpts={pts_factor}*PTS[v];[0:a:{audio_idx}]atempo={rate}[a]",
               "-map", "[v]", "-map", "[a]",
               "-c:v", "libx264", "-preset", "ultrafast", "-crf", "22", "-c:a", "aac",
               "-f", "mpegts", temp_ts]
        timeout = 3600
    else:
        convert_audio = bool(audios) and audios[audio_idx]["codec"] not in SAFE_AUDIO
        if convert_audio and session_id == state.current_session_id:
            app_state["status_text"] = f"Конвертирую звук {audios[audio_idx]['codec'].upper()} в AAC"
        cmd = [ff, "-y", "-i", src_mp4, "-map", "0:v:0"] + a_map + ["-c:v", "copy"]
        cmd += ["-c:a", "aac", "-ac", "2", "-b:a", "192k"] if convert_audio else ["-c:a", "copy"]
        cmd += ["-f", "mpegts", temp_ts]
        timeout = 300 + int(size_gb * 300)

    proc = subprocess.run(cmd, capture_output=True, timeout=timeout)
    if proc.returncode != 0 or not os.path.exists(temp_ts) or os.path.getsize(temp_ts) == 0:
        tail = proc.stderr.decode("utf-8", errors="ignore").strip().splitlines()[-1:] or [""]
        raise Exception("FFmpeg failed: " + tail[0])
    os.replace(temp_ts, session_file)

def finish_mp4(session_id, title, src_mp4, speed, audio_idx):
    info = active_sessions[session_id]
    if session_id == state.current_session_id:
        app_state.update(status="remuxing", stage="convert", status_text="Готовлю видео для ТВ", download_progress=100)
    remux_mp4(session_id, src_mp4, info["file"], speed, audio_idx)
    info["active"] = False
    if info["cancel_event"].is_set():
        return
    tv_cast_url(f"http://{LOCAL_IP}:{SERVER_PORT}/stream.ts?v={session_id}", title)
    if session_id == state.current_session_id:
        app_state.update(status="playing", stage="tv", status_text="Играет на ТВ")

DL_WORKERS = 8
DL_CHUNK = 8 * 1024 * 1024
def remote_size(url):
    """Size in bytes if the server supports Range requests, else None."""
    for _ in range(3):
        try:
            req = urllib.request.Request(url, headers={**DL_HEADERS, "Range": "bytes=0-0"})
            with urllib.request.urlopen(req, timeout=6) as r:
                cr = r.headers.get("Content-Range")
                if r.status == 206 and cr and "/" in cr and cr.rsplit("/", 1)[1].isdigit():
                    return int(cr.rsplit("/", 1)[1])
                return None  # answered, but no Range support
        except Exception:
            time.sleep(0.5)
    return None

def wants_parallel(url):
    """Only YouTube's CDN throttles single streams and rewards ranged chunks; others are fastest as ONE stream."""
    host = urllib.parse.urlparse(url).hostname or ""
    return host.endswith("googlevideo.com")

def parallel_download(url, dest, cancel_event, on_bytes, total=None, parallel=True, on_total=None):
    """Download url into dest with several concurrent Range requests (single stream fallback)."""
    if not parallel or not total or total < 2 * DL_CHUNK:
        done = 0
        with open(dest, "wb") as f:
            for attempt in range(4):
                try:
                    hdr = dict(DL_HEADERS)
                    if done:
                        hdr["Range"] = f"bytes={done}-"
                    req = urllib.request.Request(url, headers=hdr)
                    with urlopen_fast(req) as resp:
                        if done and resp.status != 206:
                            raise IOError("server cannot resume")
                        if not done and on_total and resp.headers.get("Content-Length", "").isdigit():
                            on_total(int(resp.headers["Content-Length"]))
                            total = total or int(resp.headers["Content-Length"])
                        while not cancel_event.is_set():
                            buf = resp.read(1024 * 1024)
                            if not buf:
                                break
                            f.write(buf)
                            done += len(buf)
                            on_bytes(len(buf))
                    return
                except Exception:
                    if attempt == 3 or (done and not total):
                        raise
                    time.sleep(1 + attempt)
        return

    with open(dest, "wb") as f:
        f.truncate(total)
    fd = os.open(dest, os.O_WRONLY)
    ranges = iter([(o, min(o + DL_CHUNK, total) - 1) for o in range(0, total, DL_CHUNK)])
    lock = threading.Lock()
    failed = threading.Event()
    errors = []

    def worker():
        while not cancel_event.is_set() and not failed.is_set():
            with lock:
                rng = next(ranges, None)
            if rng is None:
                return
            first, last = rng
            for attempt in range(4):
                got = 0
                try:
                    req = urllib.request.Request(url, headers={**DL_HEADERS, "Range": f"bytes={first}-{last}"})
                    with urllib.request.urlopen(req, timeout=30) as r:
                        if r.status != 206:
                            raise IOError(f"server ignored Range (HTTP {r.status})")
                        pos = first
                        while not cancel_event.is_set():
                            buf = r.read(256 * 1024)
                            if not buf:
                                break
                            os.pwrite(fd, buf, pos)
                            pos += len(buf)
                            got += len(buf)
                            on_bytes(len(buf))
                    if pos != last + 1 and not cancel_event.is_set():
                        raise IOError("short read")
                    break
                except Exception as e:
                    on_bytes(-got)
                    if attempt == 3:
                        errors.append(e)
                        failed.set()
                        return
                    time.sleep(0.5 * (attempt + 1))

    threads = [threading.Thread(target=worker, daemon=True) for _ in range(DL_WORKERS)]
    try:
        for t in threads:
            t.start()
        for t in threads:
            t.join()
    finally:
        os.close(fd)
    if errors:
        raise errors[0]

def download_dash(session_id, title, urls, speed="1.0x", audio_idx=0):
    """Download one URL (MP4) or two (separate video + audio, e.g. YouTube) fast, merge, convert, cast."""
    session_info = active_sessions.get(session_id)
    if not session_info:
        return
    cancel_event = session_info["cancel_event"]
    parts = [os.path.join(CACHE_DIR, f"temp_{session_id}.part{i}") for i in range(len(urls))]
    stop_monitor = threading.Event()
    try:
        if session_id == state.current_session_id:
            app_state.update(status="downloading", stage="download", status_text="Загружаю видео", title=title, download_progress=0)
        sizes = [remote_size(u) if wants_parallel(u) else None for u in urls]
        expected = [sum(sz or 0 for sz in sizes)]
        got = [0]
        start_time = time.time()

        def on_bytes(n):
            got[0] += n

        def on_total(n):
            expected[0] += n

        def monitor():
            while not stop_monitor.wait(0.4):
                if session_id != state.current_session_id:
                    continue
                dur = max(time.time() - start_time, 0.1)
                app_state["download_speed"] = f"{got[0] / 1048576 / dur:.1f} MB/s"
                app_state["total_size"] = f"{got[0] / 1048576:.0f} MB"
                if expected[0]:
                    app_state["download_progress"] = min(99, int(got[0] * 100 / expected[0]))
        threading.Thread(target=monitor, daemon=True).start()

        for u, dest, sz in zip(urls, parts, sizes):
            parallel_download(u, dest, cancel_event, on_bytes, total=sz, parallel=wants_parallel(u), on_total=on_total)
        stop_monitor.set()
        if cancel_event.is_set():
            return

        if len(parts) == 1:
            src = parts[0]
        else:
            if session_id == state.current_session_id:
                app_state.update(status="remuxing", stage="convert", status_text="Склеиваю видео и звук", download_progress=100)
            src = os.path.join(CACHE_DIR, f"temp_{session_id}.mkv")
            cmd = [get_ffmpeg(), "-y", "-i", parts[0], "-i", parts[1], "-map", "0:v:0", "-map", "1:a:0", "-c", "copy", "-f", "matroska", src]
            proc = subprocess.run(cmd, capture_output=True, timeout=600)
            if proc.returncode != 0:
                tail = proc.stderr.decode("utf-8", errors="ignore").strip().splitlines()[-1:] or [""]
                raise Exception("FFmpeg merge failed: " + tail[0])
            for part in parts:
                try:
                    os.remove(part)
                except OSError:
                    pass
        session_info["src_mp4"] = src
        session_info["speed"] = speed
        finish_mp4(session_id, title, src, speed, audio_idx)
    except Exception as e:
        session_info["active"] = False
        set_error(session_id, e)
    finally:
        stop_monitor.set()

def download_facebook(session_id, title, page_url, speed="1.0x", audio_idx=0, start_at=0, quality="720p"):
    session_info = active_sessions.get(session_id)
    if not session_info:
        return
    cancel_event = session_info["cancel_event"]
    dest = os.path.join(CACHE_DIR, f"fb_{session_id}.mp4")
    if os.path.exists(dest):
        try:
            os.remove(dest)
        except Exception:
            pass
    if session_id == state.current_session_id:
        app_state.update(status="downloading", stage="download", status_text="Загружаю Facebook видео", title=title, download_progress=0)
    q_val = quality.replace("p", "") if quality else "720"
    fmt = f"bv*[height<={q_val}]+ba/b[height<={q_val}]/bv*+ba/b"
    cmd = YT_DLP_BASE + ["-f", fmt, "-o", dest, page_url]
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    session_info["proc"] = proc
    try:
        while True:
            if cancel_event.is_set():
                proc.kill()
                return
            line = proc.stdout.readline()
            if not line:
                break
            m = re.search(r'\[download\]\s+([\d\.]+)%', line)
            if m and session_id == state.current_session_id:
                try:
                    pct = int(float(m.group(1)))
                    app_state["download_progress"] = min(99, pct)
                except Exception:
                    pass
        proc.wait()
        if cancel_event.is_set():
            return
        if proc.returncode != 0:
            raise Exception("yt-dlp download failed for Facebook video")
        stream_local_video(session_id, title, dest, speed=speed, start_at=start_at, audio_idx=audio_idx)
    except Exception as e:
        session_info["active"] = False
        set_error(session_id, e)

LIVE_START_BYTES = 5 * 1024 * 1024  # start the TV once this much converted video exists

def moov_in_head(head):
    """True when the MP4 index (moov atom) is fully inside the first bytes, so it can be streamed."""
    pos = 0
    while pos + 8 <= len(head):
        size, kind = struct.unpack(">I4s", head[pos:pos + 8])
        if kind == b"moov":
            return size >= 8 and pos + size <= len(head)
        if size < 8:
            return False
        pos += size
    return False

_PROXY_CHUNK = 8 * 1024 * 1024


def _start_range_proxy(target_url, cancel_event, on_bytes, headers=None):
    """Run an ephemeral localhost HTTP proxy that serves target_url with Range support.
    Upstream is read in 8 MB Range chunks: googlevideo throttles one long request to about playback speed
    (measured 0.1 MB/s) while short ranged ones come at full speed (12-16 MB/s)."""
    class RangeProxyHandler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            hdrs = dict(DL_HEADERS)
            hdrs.update(headers or {})
            m = re.match(r"bytes=(\d+)-(\d*)", self.headers.get("Range", ""))
            pos = start = int(m.group(1)) if m else 0
            end = int(m.group(2)) if m and m.group(2) else None  # inclusive
            sent_head, failures = False, 0
            while not cancel_event.is_set() and (end is None or pos <= end) and failures < 3:
                stop = pos + _PROXY_CHUNK - 1 if end is None else min(end, pos + _PROXY_CHUNK - 1)
                req = urllib.request.Request(target_url, headers={**hdrs, "Range": f"bytes={pos}-{stop}"})
                got = 0
                try:
                    with urlopen_fast(req) as r:
                        if not sent_head:
                            total = re.search(r"/(\d+)", r.headers.get("Content-Range") or "")
                            if r.status != 206 or not total:  # no range support upstream: pass the body through
                                self.send_response(r.status)
                                for k in ("Content-Type", "Content-Length"):
                                    if r.headers.get(k):
                                        self.send_header(k, r.headers.get(k))
                                self.end_headers()
                                end = -1  # stop after this body
                            else:
                                total = int(total.group(1))
                                end = total - 1 if end is None else min(end, total - 1)
                                self.send_response(206 if m else 200)
                                if m:
                                    self.send_header("Content-Range", f"bytes {start}-{end}/{total}")
                                self.send_header("Content-Length", str(end - start + 1))
                                self.send_header("Content-Type", r.headers.get("Content-Type") or "application/octet-stream")
                                self.send_header("Accept-Ranges", "bytes")
                                self.end_headers()
                            sent_head = True
                        while not cancel_event.is_set():
                            buf = r.read(256 * 1024)
                            if not buf:
                                break
                            self.wfile.write(buf)
                            on_bytes(len(buf))
                            got += len(buf)
                except (BrokenPipeError, ConnectionResetError):
                    return  # ffmpeg closed the connection (seek or exit)
                except Exception:
                    if not sent_head:
                        return
                pos += got
                failures = 0 if got else failures + 1  # a broken chunk is re-asked from where it stopped
                if end == -1:
                    return

    httpd = socketserver.ThreadingTCPServer(("127.0.0.1", 0), RangeProxyHandler)
    httpd.daemon_threads = True
    port = httpd.server_address[1]
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd, f"http://127.0.0.1:{port}/video.mp4"


_mp4_cache = {}
_mp4_cache_lock = threading.Lock()


def get_or_start_mp4_cache(url):
    """Download an MP4 URL once into CACHE_DIR so speed/seek switches reuse the local file without re-downloading."""
    url_hash = hashlib.md5(url.encode("utf-8")).hexdigest()[:16]
    mp4_path = os.path.join(CACHE_DIR, f"source_{url_hash}.mp4")
    with _mp4_cache_lock:
        entry = _mp4_cache.get(url)
        if entry and os.path.exists(entry["path"]) and (entry["complete"] or entry["active"]):
            return entry
        if os.path.exists(mp4_path) and os.path.getsize(mp4_path) > 20 * 1024 * 1024:
            sz = os.path.getsize(mp4_path)
            with open(mp4_path, "rb") as f:
                head = f.read(4 * 1024 * 1024)
            ev = threading.Event()
            ev.set()
            entry = {
                "url": url,
                "path": mp4_path,
                "total": sz,
                "downloaded": sz,
                "complete": True,
                "active": False,
                "head": head,
                "error": None,
                "started_at": time.time(),
                "ready_event": ev,
            }
            _mp4_cache[url] = entry
            return entry
        entry = {
            "url": url,
            "path": mp4_path,
            "total": 0,
            "downloaded": 0,
            "complete": False,
            "active": True,
            "head": b"",
            "error": None,
            "started_at": time.time(),
            "ready_event": threading.Event(),
        }
        _mp4_cache[url] = entry

    def _worker():
        resp = None
        try:
            resp = urlopen_fast(urllib.request.Request(url, headers=DL_HEADERS))
            total = int(resp.headers.get("Content-Length") or 0)
            entry["total"] = total
            head_chunks = []
            head_len = 0
            with open(mp4_path, "wb") as f:
                while True:
                    buf = resp.read(256 * 1024)
                    if not buf:
                        break
                    f.write(buf)
                    entry["downloaded"] += len(buf)
                    if head_len < 4 * 1024 * 1024:
                        head_chunks.append(buf)
                        head_len += len(buf)
                        if head_len >= 4 * 1024 * 1024:
                            entry["head"] = b"".join(head_chunks)[:4 * 1024 * 1024]
                            entry["ready_event"].set()
            if not entry["ready_event"].is_set():
                entry["head"] = b"".join(head_chunks)
                entry["ready_event"].set()
            if total and entry["downloaded"] < total:
                raise Exception(f"timed out: download interrupted at {entry['downloaded'] * 100 // total}%")
            entry["complete"] = True
        except Exception as e:
            entry["error"] = e
            entry["ready_event"].set()
        finally:
            entry["active"] = False
            if resp:
                try:
                    resp.close()
                except Exception:
                    pass

    threading.Thread(target=_worker, daemon=True).start()
    return entry


def stream_mp4_live(session_id, title, url, speed="1.0x", audio_idx=0, start_at=0):
    """Pipe or read a cached MP4 through ffmpeg into the session file; reuses local MP4 cache on speed/seek changes."""
    info = active_sessions.get(session_id)
    if not info:
        return
    cancel_event = info["cancel_event"]
    proc = proxy_httpd = None
    try:
        cache_entry = get_or_start_mp4_cache(url)
        if session_id == state.current_session_id and not cache_entry["complete"]:
            app_state.update(status="downloading", stage="download", status_text="Загружаю видео", title=title, download_progress=0)
        elif session_id == state.current_session_id:
            app_state.update(title=title, download_progress=100)

        cache_entry["ready_event"].wait(timeout=15)
        if cancel_event.is_set():
            return
        if cache_entry["error"] and not cache_entry["head"]:
            raise cache_entry["error"]

        head = cache_entry["head"]
        total = cache_entry["total"]
        if not moov_in_head(head):
            return download_dash(session_id, title, [url], speed, audio_idx)

        audios = [x for x in probe_streams(data=head) if x["type"] == "Audio"]
        probed_dur = probe_duration(data=head)
        if probed_dur > 0 and session_id == state.current_session_id:
            tv_player_state["duration"] = probed_dur
        if not (0 <= audio_idx < len(audios)):
            audio_idx = 0

        rate = 1.0
        if speed and speed not in ("1.0x", "1.0", "1"):
            try:
                rate = float(str(speed).replace("x", "").strip())
            except Exception:
                rate = 1.0

        seek_sec = max(0, int(start_at or 0))
        if probed_dur > 0 and seek_sec >= probed_dur - 5:
            seek_sec = 0

        fed = [0]
        start_time = time.time()

        def on_proxy_bytes(n):
            fed[0] += n

        convert_audio = bool(audios) and audios[audio_idx]["codec"] not in SAFE_AUDIO
        cmd = [get_ffmpeg(), "-y", "-nostdin", "-loglevel", "error"]

        is_cached_locally = cache_entry["complete"] and os.path.exists(cache_entry["path"])
        use_proxy = (seek_sec > 0) and not is_cached_locally

        if is_cached_locally:
            info["stream_offset"] = float(seek_sec)
            info["resumed"] = True
            if seek_sec > 0:
                cmd += ["-ss", str(seek_sec)]
            cmd += ["-i", cache_entry["path"]]
        elif use_proxy:
            info["stream_offset"] = float(seek_sec)
            info["resumed"] = True
            proxy_httpd, proxy_url = _start_range_proxy(url, cancel_event, on_proxy_bytes)
            cmd += ["-ss", str(seek_sec), "-i", proxy_url]
        else:
            info["stream_offset"] = 0.0
            cmd += ["-i", "pipe:0"]

        if abs(rate - 1.0) > 0.02:
            pts_factor = round(1.0 / rate, 4)
            if audios:
                cmd += [
                    "-filter_complex", f"[0:v:0]setpts={pts_factor}*PTS[v];[0:a:{audio_idx}]atempo={rate}[a]",
                    "-map", "[v]", "-map", "[a]",
                    "-c:v", "libx264", "-preset", "ultrafast", "-crf", "24",
                    "-c:a", "aac", "-ac", "2", "-b:a", "192k",
                ]
            else:
                cmd += [
                    "-filter_complex", f"[0:v:0]setpts={pts_factor}*PTS[v]",
                    "-map", "[v]",
                    "-c:v", "libx264", "-preset", "ultrafast", "-crf", "24",
                ]
        else:
            cmd += ["-map", "0:v:0"]
            cmd += ["-map", f"0:a:{audio_idx}"] if audios else []
            cmd += ["-c:v", "copy"] + (["-c:a", "aac", "-ac", "2", "-b:a", "192k"] if convert_audio else ["-c:a", "copy"])

        cmd += ["-f", "mpegts", info["file"]]
        use_stdin = not (is_cached_locally or use_proxy)
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE if use_stdin else None,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )

        feeder = None
        if use_stdin:
            def feed_from_cache_file():
                try:
                    with open(cache_entry["path"], "rb") as f:
                        while not cancel_event.is_set() and proc.poll() is None:
                            buf = f.read(256 * 1024)
                            if not buf:
                                if cache_entry["active"]:
                                    time.sleep(0.05)
                                    continue
                                break
                            proc.stdin.write(buf)
                            fed[0] += len(buf)
                except (BrokenPipeError, OSError, ValueError):
                    pass
                finally:
                    try:
                        proc.stdin.close()
                    except OSError:
                        pass
            feeder = threading.Thread(target=feed_from_cache_file, daemon=True)
            feeder.start()

        start_threshold = 640 * 1024 if is_cached_locally else LIVE_PREBUFFER
        cast_triggered = False
        local_stream_url = f"http://{LOCAL_IP}:{SERVER_PORT}/stream.ts?v={session_id}"
        while proc.poll() is None:
            if cancel_event.is_set():
                proc.kill()
                return
            if session_id == state.current_session_id:
                if is_cached_locally or cache_entry["complete"]:
                    app_state["download_progress"] = 100
                    app_state["download_speed"] = "Локальный кэш"
                    if total:
                        app_state["total_size"] = f"{total / 1048576:.0f} MB"
                else:
                    dl_bytes = cache_entry["downloaded"] or fed[0]
                    dur = max(time.time() - cache_entry["started_at"], 0.1)
                    app_state["download_speed"] = f"{dl_bytes / 1048576 / dur:.1f} MB/s"
                    app_state["total_size"] = f"{dl_bytes / 1048576:.0f} MB"
                    if total:
                        app_state["download_progress"] = min(99, int(dl_bytes * 100 / total))
            if not cast_triggered and os.path.exists(info["file"]) and os.path.getsize(info["file"]) >= start_threshold:
                cast_triggered = True
                if session_id == state.current_session_id:
                    app_state.update(
                        status="playing" if (is_cached_locally or cache_entry["complete"]) else "downloading",
                        stage="tv",
                        status_text="Играет на ТВ" if (is_cached_locally or cache_entry["complete"]) else "Играет на ТВ, догружаю",
                    )
                tv_cast_url(local_stream_url, title)
            time.sleep(0.08 if is_cached_locally else 0.2)

        if feeder:
            feeder.join(5)
        if cancel_event.is_set():
            return
        if proc.returncode != 0:
            tail = proc.stderr.read().decode("utf-8", errors="ignore").strip().splitlines()[-1:] or [""]
            raise Exception("FFmpeg failed: " + tail[0])
        if not is_cached_locally and not use_proxy and cache_entry["error"]:
            raise cache_entry["error"]
        info["active"] = False
        if not cast_triggered:
            tv_cast_url(local_stream_url, title)
        elif session_id == state.current_session_id and not tv_player_state.get("use_custom_player", True):
            pos = tv_get_position()
            if pos["state"] == "PLAYING":
                at = hms_to_sec(pos["rel_time"])
                info["resumed"] = at < 10
                tv_cast_url(local_stream_url, title)
                if at >= 10:
                    threading.Thread(target=resume_seek, args=(session_id, at + 2), daemon=True).start()
        if session_id == state.current_session_id:
            app_state.update(status="playing", stage="tv", status_text="Играет на ТВ", download_progress=100)
            _notify_tv_listeners()
    except Exception as e:
        info["active"] = False
        set_error(session_id, e)
    finally:
        if proc and proc.poll() is None:
            proc.kill()
        if proxy_httpd:
            try:
                proxy_httpd.shutdown()
                proxy_httpd.server_close()
            except Exception:
                pass

_drop_times = []

def _die_with_parent():
    """Linux: kill the child when the server process exits, so a restarted server leaves no orphan ffmpeg writing to the cache."""
    try:
        import ctypes, signal
        ctypes.CDLL("libc.so.6", use_errno=True).prctl(1, signal.SIGKILL)  # PR_SET_PDEATHSIG
    except Exception:
        pass

LIVE_PREBUFFER = 12 * 1024 * 1024  # bytes ffmpeg must write before the TV starts (2 MB made the TV catch up with the file and stall)

def stream_dash_live(session_id, title, urls, duration=0.0, start_at=0, speed="1.0x", headers=None, fallback=None, on_drop=None):
    """Video+audio as two inputs (YouTube DASH, HLS with a separate audio track): ffmpeg writes straight into the session
    .ts and the TV starts after ~2 MB, instead of downloading and merging the whole file first. Speed != 1.0x transcodes.
    If ffmpeg dies before the TV started, fallback() (the old full download) runs instead; if it dies later (network
    drop, expired link), on_drop() restarts the cast from the TV position, at most 3 times per 10 minutes."""
    info = active_sessions.get(session_id)
    if not info:
        return
    cancel_event = info["cancel_event"]
    proc = None
    proxies = []
    cast = False
    try:
        if session_id == state.current_session_id:
            app_state.update(status="downloading", stage="download", status_text="Запускаю поток", title=title, download_progress=0)
            if duration > 0:
                tv_player_state["duration"] = float(duration)
            _notify_tv_listeners()
        seek = max(0, int(start_at or 0))
        if duration > 0 and seek >= duration - 5:
            seek = 0
        rate = 1.0
        if speed and speed not in ("1.0x", "1.0", "1"):
            try:
                rate = float(str(speed).replace("x", "").strip())
            except ValueError:
                rate = 1.0
        info["stream_offset"] = float(seek)
        info["start_at"] = float(seek)
        info["resumed"] = True
        sys_ff = "/usr/bin/ffmpeg"  # the bundled static ffmpeg crashes on https and is 3x slower through a proxy
        use_sys = os.path.exists(sys_ff)
        cmd = [sys_ff if use_sys else get_ffmpeg(), "-y", "-nostdin", "-loglevel", "error"]
        hdr = "".join(f"{k}: {v}\r\n" for k, v in (headers or {}).items())
        for u in urls[:2]:
            if use_sys and "googlevideo.com" not in u:
                cmd += ["-user_agent", DL_HEADERS["User-Agent"], "-reconnect", "1", "-reconnect_streamed", "1", "-reconnect_delay_max", "5"]
                if hdr:
                    cmd += ["-headers", hdr]
                cmd += (["-ss", str(seek)] if seek else []) + ["-i", u]
            else:
                httpd, purl = _start_range_proxy(u, cancel_event, lambda n: None, headers=headers)
                proxies.append(httpd)
                cmd += (["-ss", str(seek)] if seek else []) + ["-i", purl]
        if abs(rate - 1.0) > 0.02:
            cmd += ["-filter_complex", f"[0:v:0]setpts={round(1.0 / rate, 4)}*PTS[v];[1:a:0]atempo={rate}[a]", "-map", "[v]", "-map", "[a]",
                    "-c:v", "libx264", "-preset", "ultrafast", "-crf", "24"]
        else:
            cmd += ["-map", "0:v:0", "-map", "1:a:0", "-c:v", "copy"]
        cmd += ["-c:a", "aac", "-ac", "2", "-b:a", "192k", "-f", "mpegts", info["file"]]
        proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, preexec_fn=_die_with_parent)
        info["procs"].add(proc)  # cancel_session() kills it at once instead of waiting for the poll loop
        local_url = f"http://{LOCAL_IP}:{SERVER_PORT}/stream.ts?v={session_id}"
        last_log, last_size = time.time(), 0
        while proc.poll() is None:
            if cancel_event.is_set():
                proc.kill()
                return
            if os.path.exists(info["file"]):
                now = time.time()
                if now - last_log >= 15:
                    size = os.path.getsize(info["file"])
                    print("live remux #%s: %.1f MB written, %.2f MB/s" % (session_id, size / 1048576, (size - last_size) / 1048576 / (now - last_log)), flush=True)
                    last_log, last_size = now, size
            if not cast and os.path.exists(info["file"]) and os.path.getsize(info["file"]) >= LIVE_PREBUFFER:
                cast = True
                if session_id == state.current_session_id:
                    app_state.update(status="downloading", stage="tv", status_text="Играет на ТВ, догружаю")
                tv_cast_url(local_url, title)
            time.sleep(0.2)
        if cancel_event.is_set():
            return
        if proc.returncode != 0:
            tail = proc.stderr.read().decode("utf-8", errors="ignore").strip().splitlines()[-1:] or [""]
            raise Exception("FFmpeg failed: " + tail[0])
        info["active"] = False
        if not cast:
            tv_cast_url(local_url, title)
        if session_id == state.current_session_id:
            app_state.update(status="playing", stage="tv", status_text="Играет на ТВ", download_progress=100)
            _notify_tv_listeners()
    except Exception as e:
        if fallback and not cast and not cancel_event.is_set():
            print("live remux failed, falling back to full download:", e, flush=True)
            fallback()
            return
        now = time.time()
        _drop_times[:] = [t for t in _drop_times if now - t < 600]
        if on_drop and cast and not cancel_event.is_set() and len(_drop_times) < 3:
            _drop_times.append(now)
            print("live remux dropped mid-playback, restarting:", e, flush=True)
            if session_id == state.current_session_id:
                app_state.update(status="downloading", stage="download", status_text="Связь прервалась, перезапускаю…")
                _notify_tv_listeners()
            on_drop()
            return
        info["active"] = False
        set_error(session_id, e)
    finally:
        if proc and proc.poll() is None:
            proc.kill()
        for h in proxies:
            try:
                h.shutdown()
                h.server_close()
            except Exception:
                pass

def stream_nextembed_live(session_id, title, master_url, track, quality, speed, referer, start_at=0, on_drop=None):
    """Alternative audio track of a nextembed HLS: pick the video variant + audio playlist and remux them live."""
    headers = {"User-Agent": "Mozilla/5.0", "Referer": referer}
    old = lambda: download_nextembed(session_id, title, master_url, track, quality, speed, referer)
    try:
        variants, audios = parse_master(curl_fetch(master_url, headers, max_time=15), master_url)
        want = int(re.sub(r"\D", "", quality) or 720)
        below = sorted([v for v in variants if v[0] <= want], reverse=True)
        vurl = (below[0] if below else min(variants))[1]
        aurl = audios[track][1] if audios and track < len(audios) else audios[0][1]
        body = curl_fetch(vurl, headers, max_time=15)
        dur = sum(float(x) for x in re.findall(r"#EXTINF:([\d.]+)", body))
    except Exception:
        return old()
    stream_dash_live(session_id, title, [vurl, aurl], dur, start_at, speed, headers, fallback=old, on_drop=on_drop)

def download_and_stream_mp4(session_id, title, mp4_url, speed="1.0x", audio_idx=0, start_at=0):
    stream_mp4_live(session_id, title, mp4_url, speed, audio_idx, start_at=start_at)

def stream_local_video(session_id, title, resolved_path, speed="1.0x", audio_idx=0, start_at=0):
    """Remux/transcode a local video file on the laptop into the session TS file with audio injection if needed."""
    info = active_sessions.get(session_id)
    if not info:
        return
    cancel_event = info["cancel_event"]
    if cancel_event.is_set():
        return
    proc = None
    try:
        probed_dur, audios = probe_local_media(resolved_path)
        if cancel_event.is_set():
            return
        if probed_dur > 0 and session_id == state.current_session_id:
            tv_player_state["duration"] = probed_dur

        rate = 1.0
        if speed and speed not in ("1.0x", "1.0", "1"):
            try:
                rate = float(str(speed).replace("x", "").strip())
            except Exception:
                rate = 1.0

        seek_sec = max(0, int(float(start_at or 0)))
        if probed_dur > 0 and seek_sec >= probed_dur - 3:
            seek_sec = 0

        info["stream_offset"] = float(seek_sec)
        info["start_at"] = float(seek_sec)
        info["resumed"] = True

        ff = get_ffmpeg()
        probe_cmd = [ff, "-hide_banner", "-i", resolved_path]
        probe_p = subprocess.run(probe_cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, errors="ignore")
        m_v = re.search(r"Stream #\d+:\d+(?:\([^)]+\))?:\s*Video:\s*([a-zA-Z0-9_-]+)", probe_p.stderr)
        v_codec = m_v.group(1).lower() if m_v else ""
        can_copy_video = (abs(rate - 1.0) <= 0.02) and (v_codec in ("h264", "avc", "avc1"))

        cmd = [ff, "-y", "-nostdin", "-loglevel", "error"]
        if seek_sec > 0:
            cmd += ["-ss", str(seek_sec)]
        cmd += ["-i", resolved_path]

        has_audio = bool(audios)
        if not (0 <= audio_idx < len(audios)):
            audio_idx = 0

        if not has_audio:
            cmd += ["-f", "lavfi", "-i", "anullsrc=channel_layout=stereo:sample_rate=44100"]
            if can_copy_video:
                cmd += [
                    "-map", "0:v:0", "-map", "1:a:0",
                    "-c:v", "copy",
                    "-c:a", "aac", "-b:a", "128k",
                    "-shortest"
                ]
            else:
                pts_factor = round(1.0 / rate, 4) if abs(rate - 1.0) > 0.02 else 1.0
                cmd += [
                    "-filter_complex", f"[0:v:0]setpts={pts_factor}*PTS[v]",
                    "-map", "[v]", "-map", "1:a:0",
                    "-c:v", "libx264", "-preset", "ultrafast", "-crf", "23",
                    "-c:a", "aac", "-b:a", "128k",
                    "-shortest"
                ]
        else:
            if abs(rate - 1.0) > 0.02:
                pts_factor = round(1.0 / rate, 4)
                cmd += [
                    "-filter_complex", f"[0:v:0]setpts={pts_factor}*PTS[v];[0:a:{audio_idx}]atempo={rate}[a]",
                    "-map", "[v]", "-map", "[a]",
                    "-c:v", "libx264", "-preset", "ultrafast", "-crf", "23",
                    "-c:a", "aac", "-ac", "2", "-b:a", "192k",
                ]
            elif can_copy_video:
                audio_codec_name = audios[audio_idx].get("codec", "").lower()
                convert_audio = ("aac" not in audio_codec_name and "mp3" not in audio_codec_name)
                cmd += [
                    "-map", "0:v:0", "-map", f"0:a:{audio_idx}",
                    "-c:v", "copy",
                    "-c:a", "aac" if convert_audio else "copy"
                ]
                if convert_audio:
                    cmd += ["-b:a", "192k"]
            else:
                cmd += [
                    "-map", "0:v:0", "-map", f"0:a:{audio_idx}",
                    "-c:v", "libx264", "-preset", "ultrafast", "-crf", "23",
                    "-c:a", "aac", "-ac", "2", "-b:a", "192k"
                ]

        cmd += ["-f", "mpegts", info["file"]]

        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE
        )
        info.setdefault("procs", set()).add(proc)
        info["ffmpeg_proc"] = proc

        local_stream_url = f"http://{LOCAL_IP}:{SERVER_PORT}/stream.ts?v={session_id}"
        cast_triggered = False
        start_threshold = 512 * 1024

        while proc.poll() is None:
            if cancel_event.is_set():
                proc.kill()
                return
            cur_sz = os.path.getsize(info["file"]) if os.path.exists(info["file"]) else 0
            if not cast_triggered and cur_sz >= start_threshold:
                cast_triggered = True
                if session_id == state.current_session_id:
                    app_state.update(
                        status="playing",
                        stage="tv",
                        status_text="Играет с ноутбука",
                        download_progress=100,
                        download_speed="Файл на ноутбуке",
                    )
                tv_cast_url(local_stream_url, title)
            time.sleep(0.04)

        info.get("procs", set()).discard(proc)
        if cancel_event.is_set():
            return
        if proc.returncode != 0:
            err = proc.stderr.read().decode("utf-8", errors="ignore").strip().splitlines()[-1:] or [""]
            raise Exception("FFmpeg failed: " + err[0])

        info["active"] = False
        if not cast_triggered:
            cast_triggered = True
            if session_id == state.current_session_id:
                app_state.update(
                    status="playing",
                    stage="tv",
                    status_text="Играет с ноутбука",
                    download_progress=100,
                    download_speed="Файл на ноутбуке",
                )
            tv_cast_url(local_stream_url, title)
        elif session_id == state.current_session_id:
            app_state.update(
                status="playing",
                stage="tv",
                status_text="Играет с ноутбука",
                download_progress=100,
            )
            _notify_tv_listeners()
    except Exception as e:
        info["active"] = False
        set_error(session_id, e)
    finally:
        if proc and proc.poll() is None:
            proc.kill()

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

def resume_seek(session_id, start_at):
    """Jump to start_at once the TV plays and the file is complete (live-growing streams cannot seek)."""
    if start_at < 10:
        return
    deadline = time.time() + 40 * 60
    while time.time() < deadline:
        time.sleep(1.5)
        info = active_sessions.get(session_id)
        if session_id != state.current_session_id or not info or info["cancel_event"].is_set() or info.get("resumed"):
            return
        if info.get("active"):
            continue
        pos = tv_get_position()
        if pos["state"] == "PLAYING" and hms_to_sec(pos["duration"]) > start_at + 5:
            tv_seek(sec_to_hms(start_at))
            info["resumed"] = True
            return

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
    global app_state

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
            state, rel, dur = pos["state"], hms_to_sec(pos["rel_time"]), hms_to_sec(pos["duration"])
            if state == "PLAYING" or state.startswith("PAUSED"):
                seen["playing"] = True
                if dur > 0:
                    seen["rel"], seen["dur"] = rel, dur
                if dur > 60 and rel > 5 and info.get("resumed", True):
                    update_history(url, episode, position=rel, duration=dur, completed=bool(rel >= dur * 0.90))
            elif state in ("STOPPED", "NO_MEDIA_PRESENT") and seen["playing"] and not seen["fired"]:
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

def build_tv_state_payload():
    url = normalize_url(app_state.get("url") or "")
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
    cur_hist_item = next((it for it in hist_payload if it.get("url") == url), None)
    cur_watched_eps = cur_hist_item.get("watched_episodes", {}) if cur_hist_item else {}
    cur_thumb = (cur_hist_item.get("thumb") if cur_hist_item else "") or cached.get("thumb") or ""
    return {
        "status": app_state.get("status", "idle"),
        "stage": app_state.get("stage", "extract"),
        "status_text": app_state.get("status_text", ""),
        "title": app_state.get("title") or tv_player_state.get("title") or "No media playing",
        "url": url,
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
        "is_favorite": is_favorite(url),
        "watched_episodes": cur_watched_eps,
    }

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
                    tv_player_state.pop("pending_seek", None)
                    if abs(float(tv_player_state.get("position") or 0) - ps["target"]) > 5:
                        tv_seek(ps["target"])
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

if __name__ == "__main__":
    cleanup_cache(max_age=60 * 60)  # keep the last hour so a restart does not cut playback
    threading.Thread(target=refresh_tv, daemon=True).start()
    threading.Thread(target=tracker_loop, daemon=True).start()
    server = ThreadedServer(("0.0.0.0", SERVER_PORT), TVCasterHandler)
    print(f"TV Caster Web App running on http://{LOCAL_IP}:{SERVER_PORT}")
    for problem in check_environment():
        print("WARNING:", problem, flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
