"""What a link is: URL normalization, title search, seasons/episodes/voice-overs (inspect_url)."""
import json
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from extractors.facebook import is_facebook, extract_facebook
from extractors.lsm import is_replay_lsm, extract_replay_lsm
from extractors.nextembed import is_nextembed, nextembed_structure
from extractors.kinogo import extract_kinogo, IMDB_RE, _kinogo_url_cache, _kinogo_url_lock, resolve_kinogo_url, _kinogo_title_cache, resolve_kinozed_url, is_blocked_site, is_kinogo
from extractors.net import urlopen_fast
from extractors.rezka import REZKA_URL_RE, is_rezka, rezka_structure, extract_rezka
from extractors.mover import is_mover, extract_mover
from extractors.liveball import is_liveball, extract_liveball, is_liveball_home, liveball_matches
from extractors.sportacentrs import is_sportacentrs, extract_sportacentrs
from extractors.seasonvar import is_seasonvar, seasonvar_structure
from caster.state import _cache_put, _inspect_cache, _notify_tv_listeners
from caster.local_media import get_or_generate_local_thumb, is_local_file, neighbor_local_video, probe_local_media, resolve_local_path, search_local_videos
from caster.history import build_tv_history_payload, shift_episode_url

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
