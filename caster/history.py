"""history.json, favorites.json, queue.json storage and the TV-side payloads built from them."""
import html
import json
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from caster.state import BASE_DIR, FAVORITES_FILE, HISTORY_FILE
from caster.local_media import get_or_generate_local_thumb, is_local_file, resolve_local_path

# ---------------- History ----------------
HISTORY_LIMIT = 50
history_lock = threading.Lock()

def load_history():
    if os.path.exists(HISTORY_FILE):
        try:
            with open(HISTORY_FILE, "r") as f:
                return json.load(f)
        except Exception:
            return []
    return []

def _save_history(hist):
    try:
        tmp = HISTORY_FILE + ".tmp"
        with open(tmp, "w") as f:
            json.dump(hist, f, indent=2, ensure_ascii=False)
        os.replace(tmp, HISTORY_FILE)
    except Exception:
        pass

def _same(h, url, episode):
    return h.get("url") == url and (h.get("episode") or None) == (episode or None)

def add_history(title, url, episode=None, **extra):
    with history_lock:
        hist = load_history()
        old = next((h for h in hist if _same(h, url, episode)), {})
        hist = [h for h in hist if not _same(h, url, episode)]
        entry = dict(old)
        entry.update({"title": title, "url": url, "timestamp": int(time.time())})
        if episode:
            entry["episode"] = episode
        entry.update({k: v for k, v in extra.items() if v is not None})
        hist.insert(0, entry)
        _save_history(hist[:HISTORY_LIMIT])

def update_history(url, episode=None, **fields):
    clean_fields = {k: v for k, v in fields.items() if v is not None}
    if not clean_fields:
        return
    with history_lock:
        hist = load_history()
        updated = False
        for h in hist:
            if episode is None and "thumb" in clean_fields and h.get("url") == url:
                h.update(clean_fields)
                updated = True
            elif _same(h, url, episode):
                h.update(clean_fields)
                _save_history(hist)
                return
        if updated:
            _save_history(hist)

def clean_show_title(raw_title: str) -> str:
    """Strip episode/season/quality/voiceover suffixes to get a clean series/movie title."""
    t = (raw_title or "").strip()
    t = re.sub(r"\[.*?\]", "", t)
    t = re.sub(r"\(.*?\)", "", t)
    t = re.sub(r"\s*[–—-]*\s*\d+\s*сезон.*", "", t, flags=re.I)
    t = re.sub(r"\s*[–—-]*\s*\d+\s*серия.*", "", t, flags=re.I)
    t = re.sub(r"\s*[–—-]*\s*s\d+e\d+.*", "", t, flags=re.I)
    t = re.sub(r"\s+", " ", t).strip(" -–—:·")
    return t or raw_title or "Без названия"

def build_tv_history_payload(raw_history=None) -> list:
    """Group watched history by URL so each series/movie appears once with its latest state and watched_episodes map."""
    hist = raw_history if raw_history is not None else load_history()
    by_url = {}
    ordered_urls = []
    for h in hist:
        u = h.get("url")
        if not u:
            continue
        if u not in by_url:
            ordered_urls.append(u)
            by_url[u] = {
                "primary": dict(h),
                "watched_episodes": {},
                "thumb": h.get("thumb", ""),
            }
        group = by_url[u]
        if not group["thumb"] and h.get("thumb"):
            group["thumb"] = h.get("thumb")
        ep = h.get("episode")
        if ep and ep not in group["watched_episodes"]:
            ep_pos = float(h.get("position") or 0)
            ep_dur = float(h.get("duration") or 0)
            ep_pct = min(100, max(0, int(round(ep_pos * 100.0 / ep_dur)))) if ep_dur > 0 else 0
            ep_done = bool(h.get("completed") or (ep_dur > 60 and ep_pos >= ep_dur * 0.90))
            group["watched_episodes"][ep] = {
                "position": ep_pos,
                "duration": ep_dur,
                "progress_pct": ep_pct,
                "completed": ep_done,
                "timestamp": int(h.get("timestamp") or 0),
            }
    items = []
    for u in ordered_urls:
        group = by_url[u]
        p = group["primary"]
        pos = float(p.get("position") or 0)
        dur = float(p.get("duration") or 0)
        pct = min(100, max(0, int(round(pos * 100.0 / dur)))) if dur > 0 else 0
        completed = bool(p.get("completed") or (dur > 60 and pos >= dur * 0.90))
        raw_title = p.get("title") or u
        is_series = bool(
            p.get("episode")
            or group["watched_episodes"]
            or re.search(r"(\d+\s*сезон|\d+\s*серия|s\d+e\d+)", raw_title, re.I)
        )
        items.append({
            "title": raw_title,
            "series_title": clean_show_title(raw_title),
            "url": u,
            "episode": p.get("episode"),
            "position": pos,
            "duration": dur,
            "progress_pct": pct,
            "completed": completed,
            "thumb": group["thumb"] or "",
            "quality": p.get("quality") or "720p",
            "speed": p.get("speed") or "1.0x",
            "translation_id": p.get("translation_id"),
            "translation_title": p.get("translation_title"),
            "timestamp": int(p.get("timestamp") or 0),
            "is_series": is_series,
            "is_favorite": is_favorite(u),
            "watched_episodes": group["watched_episodes"],
        })
    return items

favorites_lock = threading.Lock()

def load_favorites() -> list:
    if os.path.exists(FAVORITES_FILE):
        try:
            with open(FAVORITES_FILE, "r") as f:
                return json.load(f)
        except Exception:
            return []
    return []

def _save_favorites(favs):
    try:
        tmp = FAVORITES_FILE + ".tmp"
        with open(tmp, "w") as f:
            json.dump(favs, f, indent=2, ensure_ascii=False)
        os.replace(tmp, FAVORITES_FILE)
    except Exception:
        pass

def is_favorite(url: str) -> bool:
    if not url:
        return False
    favs = load_favorites()
    return any(f.get("url") == url for f in favs)

def toggle_favorite(url: str, title: str = None, thumb: str = None) -> bool:
    if not url:
        return False
    with favorites_lock:
        favs = load_favorites()
        exists = next((f for f in favs if f.get("url") == url), None)
        if exists:
            favs = [f for f in favs if f.get("url") != url]
            _save_favorites(favs)
            return False
        hist = load_history()
        matching_h = next((h for h in hist if h.get("url") == url), None)
        resolved_title = title or (matching_h.get("title") if matching_h else url)
        resolved_thumb = thumb or (matching_h.get("thumb") if matching_h else "")
        entry = {
            "url": url,
            "title": resolved_title,
            "series_title": clean_show_title(resolved_title),
            "thumb": resolved_thumb,
            "timestamp": int(time.time()),
        }
        favs.insert(0, entry)
        _save_favorites(favs)
        if not resolved_thumb:
            threading.Thread(target=fetch_thumb, args=(url,), daemon=True).start()
        return True

def build_tv_favorites_payload() -> list:
    """Build list of favorites enriched with latest watched state from history."""
    favs = load_favorites()
    if not favs:
        return []
    hist_items = build_tv_history_payload()
    hist_by_url = {h["url"]: h for h in hist_items}
    out = []
    for f in favs:
        u = f.get("url")
        if not u:
            continue
        h = hist_by_url.get(u)
        raw_title = f.get("title") or (h.get("title") if h else u)
        item = {
            "url": u,
            "title": raw_title,
            "series_title": f.get("series_title") or clean_show_title(raw_title),
            "thumb": f.get("thumb") or (h.get("thumb") if h else ""),
            "timestamp": int(f.get("timestamp") or 0),
            "is_favorite": True,
            "is_series": bool(h.get("is_series")) if h else bool(re.search(r"(\d+\s*сезон|\d+\s*серия|s\d+e\d+)", raw_title, re.I)),
            "episode": h.get("episode") if h else None,
            "position": h.get("position", 0.0) if h else 0.0,
            "duration": h.get("duration", 0.0) if h else 0.0,
            "progress_pct": h.get("progress_pct", 0) if h else 0,
            "completed": h.get("completed", False) if h else False,
            "quality": h.get("quality", "720p") if h else "720p",
            "speed": h.get("speed", "1.0x") if h else "1.0x",
            "translation_id": h.get("translation_id") if h else None,
            "translation_title": h.get("translation_title") if h else None,
            "watched_episodes": h.get("watched_episodes", {}) if h else {},
        }
        out.append(item)
    return out

def delete_history(url=None, episode=None):
    with history_lock:
        hist = [] if url is None else [h for h in load_history() if not _same(h, url, episode)]
        _save_history(hist)

def fetch_thumb(url):
    """Best-effort og:image lookup or local thumbnail extraction so history entries get a picture."""
    if is_local_file(url):
        p = resolve_local_path(url)
        if p:
            thumb = get_or_generate_local_thumb(p)
            if thumb:
                update_history(url, thumb=thumb)
        return
    if not url.startswith("http"):
        return
    kp_m = re.search(r'(?:kp[=/]|movie/)(\d{3,8})', url)
    if kp_m:
        update_history(url, thumb=f"https://st.kp.yandex.net/images/film_iphone/iphone360_{kp_m.group(1)}.jpg")
        return
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=6) as r:
            page = r.read(400000).decode("utf-8", errors="ignore")
        m = (re.search(r'<meta[^>]+property=["\']og:image["\'][^>]+content=["\']([^"\']+)', page)
             or re.search(r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+property=["\']og:image["\']', page)
             or re.search(r'<img[^>]+src=["\'](/uploads/posts/[^"\']+)["\']', page))
        if m:
            img = urllib.parse.urljoin(url, html.unescape(m.group(1)))
            if img.startswith("http"):
                update_history(url, thumb=img)
    except Exception:
        pass

def shift_episode_url(url, delta):
    """Guess a neighbouring episode URL from common patterns (…/3-episode, …/episode-3)."""
    for pat in (r'(\d+)(-episode)', r'(episode[-_/=]?)(\d+)', r'(\d+)(-seriya)'):
        m = re.search(pat, url)
        if m:
            g = m.groups()
            num_i = 0 if g[0].isdigit() else 1
            n = int(g[num_i]) + delta
            if n < 1:
                return None
            repl = (str(n) + g[1]) if num_i == 0 else (g[0] + str(n))
            return url[:m.start()] + repl + url[m.end():]
    return None

def next_episode_url(url):
    return shift_episode_url(url, 1)

def prev_episode_url(url):
    return shift_episode_url(url, -1)

QUEUE_FILE = os.path.join(BASE_DIR, "queue.json")
queue_lock = threading.Lock()

def load_queue() -> list:
    try:
        with open(QUEUE_FILE, "r") as f:
            q = json.load(f)
        return q if isinstance(q, list) else []
    except Exception:
        return []

def _save_queue(q):
    try:
        tmp = QUEUE_FILE + ".tmp"
        with open(tmp, "w") as f:
            json.dump(q, f, indent=2, ensure_ascii=False)
        os.replace(tmp, QUEUE_FILE)
    except Exception:
        pass

def queue_add(items) -> list:
    """Append items (dicts with at least `url`) to the queue; returns the new queue."""
    with queue_lock:
        q = load_queue()
        for it in items:
            url = (it.get("url") or "").strip()
            if not url:
                continue
            q.append({
                "id": "%d%03d" % (int(time.time() * 1000), len(q)),
                "url": url,
                "title": it.get("title") or url,
                "episode": it.get("episode") or None,
                "translation_id": it.get("translation_id"),
                "translation_title": it.get("translation_title") or None,
                "quality": it.get("quality") or "720p",
                "speed": it.get("speed") or "1.0x",
            })
        _save_queue(q)
        return q

def queue_remove(item_id) -> list:
    with queue_lock:
        q = [i for i in load_queue() if i.get("id") != item_id]
        _save_queue(q)
        return q

def queue_move(item_id, delta) -> list:
    with queue_lock:
        q = load_queue()
        idx = next((n for n, i in enumerate(q) if i.get("id") == item_id), None)
        if idx is not None:
            new = max(0, min(len(q) - 1, idx + delta))
            q.insert(new, q.pop(idx))
            _save_queue(q)
        return q

def queue_clear() -> list:
    with queue_lock:
        _save_queue([])
    return []

def queue_pop(item_id=None):
    """Remove and return the first queue item (or the one with `item_id`)."""
    with queue_lock:
        q = load_queue()
        idx = 0 if item_id is None else next((n for n, i in enumerate(q) if i.get("id") == item_id), None)
        if idx is None or idx >= len(q):
            return None
        item = q.pop(idx)
        _save_queue(q)
        return item
