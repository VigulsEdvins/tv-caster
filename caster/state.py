"""Shared state and small helpers: paths, app_state, sessions registry, settings, TV player state, errors."""
import glob
import json
import os
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import shutil
from extractors.tools import VENV_DIR

TV_IP = "192.168.1.105"
TV_PORT = 38388
SERVER_PORT = 8080
BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))  # the project root
CACHE_DIR = os.path.join(BASE_DIR, "media_cache")
CURRENT_FILE = os.path.join(CACHE_DIR, "current.ts")
HISTORY_FILE = os.path.join(BASE_DIR, "history.json")
FAVORITES_FILE = os.path.join(BASE_DIR, "favorites.json")
# Optional venv with yt-dlp and imageio-ffmpeg; override with TV_CASTER_VENV
CACHE_MAX_BYTES = 4 * 1024 ** 3  # keep at most ~4 GB of old cache files (the ones in use are never removed)
CACHE_MAX_AGE = 45 * 60  # seconds; older cache files are removed when a new cast starts

os.makedirs(CACHE_DIR, exist_ok=True)

def cleanup_cache(keep=(), max_age=CACHE_MAX_AGE):
    now = time.time()
    for name in os.listdir(CACHE_DIR):
        path = os.path.join(CACHE_DIR, name)
        try:
            if path in keep or not os.path.isfile(path):
                continue
            if now - os.path.getmtime(path) >= max_age:
                os.remove(path)
        except OSError:
            pass
    # size cap: long films leave multi-GB files, drop the oldest ones first until the cache fits
    files = []
    for name in os.listdir(CACHE_DIR):
        path = os.path.join(CACHE_DIR, name)
        try:
            if os.path.isfile(path) and path not in keep:
                files.append((os.path.getmtime(path), os.path.getsize(path), path))
        except OSError:
            pass
    total = sum(f[1] for f in files)
    for _, size, path in sorted(files):
        if total <= CACHE_MAX_BYTES:
            break
        try:
            os.remove(path)
            total -= size
        except OSError:
            pass

# State management
app_state = {
    "status": "idle", # idle, preparing, downloading, remuxing, casting, playing, error
    "status_text": "Ready to cast",
    "title": "No media playing",
    "url": "",
    "download_progress": 0,
    "download_speed": "0 MB/s",
    "total_size": "0 MB",
    "last_error": "",
    "error_hint": "",
    "stage": "extract",  # extract, download, convert, tv
    "started_at": 0,
    "audio_tracks": [],
    "audio_index": 0,
    "opts": {},
    "episode": None,
}
active_sessions = {}
current_session_id = 0
session_lock = threading.Lock()

def get_ffmpeg():
    import sys
    system_ffmpeg = shutil.which("ffmpeg")
    if system_ffmpeg:
        return system_ffmpeg
    sys.path.extend(glob.glob(os.path.join(VENV_DIR, "lib", "python3*", "site-packages")))
    import imageio_ffmpeg
    return imageio_ffmpeg.get_ffmpeg_exe()

def get_local_ip():
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect((TV_IP, 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return "192.168.1.116"

LOCAL_IP = get_local_ip()

# ---------------- TV (DLNA renderer) discovery ----------------
TV_STATE_FILE = os.path.join(BASE_DIR, "tv.json")
SETTINGS_FILE = os.path.join(BASE_DIR, "settings.json")

# ---------------- Settings ----------------
settings = {"autonext": True, "direct_stream": True}
try:
    with open(SETTINGS_FILE) as f:
        settings.update(json.load(f))
except Exception:
    pass

def save_settings():
    try:
        with open(SETTINGS_FILE, "w") as f:
            json.dump(settings, f, indent=2)
    except OSError:
        pass

# ---------------- Errors ----------------
_phase_t0 = {}

def phase(session_id, name):
    """Log how long each step of a cast took (visible in `journalctl --user -u tv-caster`)."""
    t0 = _phase_t0.setdefault(session_id, time.time())
    print(f"[cast {session_id % 100000}] {name} +{time.time() - t0:.1f}s", flush=True)

def nice_title(title, url):
    """yt-dlp names direct playlists 'index'; show the site instead."""
    if (title or "").strip().lower() in ("", "index", "master", "playlist", "video", "stream", "manifest"):
        return f"Видео ({urllib.parse.urlparse(url).hostname})"
    return title

def friendly_error(e):
    """Map low-level exceptions to a short message plus a hint on what to do."""
    s = str(e)
    low = s.lower()
    if isinstance(e, urllib.error.HTTPError):
        if e.code in (401, 403):
            return ("Источник отказал в доступе (%d)" % e.code, "Ссылка могла устареть или нужна авторизация. Откройте её в браузере и скопируйте заново.")
        if e.code == 404:
            return ("Видео не найдено (404)", "Проверьте ссылку: страница удалена или адрес изменился.")
        if e.code == 429:
            return ("Источник просит подождать (429)", "Слишком много запросов. Повторите через минуту.")
        return ("Источник ответил ошибкой %d" % e.code, "Повторите попытку позже.")
    if isinstance(e, (subprocess.TimeoutExpired, socket.timeout, TimeoutError)) or "timed out" in low:
        return ("Источник отвечает слишком медленно", "Повторите или выберите меньшее качество.")
    if "could not locate stream metadata" in low or "kinogo extraction failed" in low:
        return ("Не удалось получить видео со страницы", "Если страница открывается в браузере, сайт мог поменять вёрстку и нужно обновить экстрактор.")
    if "vk" in low and ("hls" in low or "video id" in low or "playlist" in low):
        return ("VK-видео недоступно", "Оно закрыто, удалено или ссылка неполная.")
    if "not in player" in low:
        return ("Этого названия нет в плеере", "Попробуйте другое название или найдите сериал на другом сайте.")
    if "cloudflare" in low:
        return ("Сайт закрыт защитой от ботов", "Откройте страницу в браузере, найдите плеер (адрес вида api.nextembed.ws/embed/movie/…) и вставьте его ссылку сюда.")
    if "voice-over unavailable" in low:
        return ("Этой озвучки нет для выбранной серии", "Выберите другую озвучку (например, LostFilm) и запустите снова.")
    if "no ts segments" in low:
        return ("Плейлист видео пустой", "Источник не отдал сегменты. Попробуйте другое качество или озвучку.")
    if "ffmpeg" in low:
        return ("Не удалось подготовить видео для ТВ", "Формат не поддерживается. Попробуйте другое качество.")
    if ("yt-dlp" in low or "generic" in low) and ("404" in low or "403" in low or "denied" in low):
        return ("Сайт не отдал страницу серверу", "Возможно, там проверка «я не робот». Откройте страницу в браузере, найдите в DevTools → Network ссылку .m3u8 или .mp4 и вставьте её сюда.")
    if "yt-dlp" in low or "unsupported url" in low:
        return ("Не получилось найти видео по ссылке", "Сайт не поддерживается или видео закрыто.")
    if isinstance(e, (urllib.error.URLError, ConnectionError, OSError)):
        return ("Нет соединения с источником", "Проверьте интернет и повторите.")
    return ("Ошибка: " + s[:200], "Нажмите «Повторить». Если повторяется, посмотрите журнал: journalctl --user -u tv-caster.")

def set_error(session_id, e):
    msg, hint = friendly_error(e) if isinstance(e, BaseException) else (str(e), "")
    print("Error:", e)
    if session_id == current_session_id:
        app_state.update(status="error", status_text=msg, last_error=msg, error_hint=hint)

def sec_to_hms(sec):
    sec = max(0, int(sec))
    return "%02d:%02d:%02d" % (sec // 3600, (sec % 3600) // 60, sec % 60)

def hms_to_sec(t):
    try:
        parts = [int(float(x)) for x in t.split(":")]
    except Exception:
        return 0
    if len(parts) == 3:
        return parts[0] * 3600 + parts[1] * 60 + parts[2]
    if len(parts) == 2:
        return parts[0] * 60 + parts[1]
    return 0

tv_player_state = {
    "stream_url": "",
    "title": "No media playing",
    "session_id": 0,
    "state": "STOPPED",       # PLAYING, PAUSED_PLAYBACK, STOPPED
    "position": 0.0,          # seconds
    "duration": 0.0,          # seconds
    "volume": 80,
    "last_report_at": 0.0,
    "command_seq": 0,
    "last_command": {"seq": 0, "type": "none", "target": None},
    "use_custom_player": True,
}
_inspect_cache = {}
_tv_event_cond = threading.Condition()

def _issue_tv_command(cmd_type, target=None):
    with _tv_event_cond:
        seq = tv_player_state["command_seq"] + 1
        tv_player_state["command_seq"] = seq
        tv_player_state["last_command"] = {
            "seq": seq,
            "type": cmd_type,
            "target": target,
            "ts": time.time(),
        }
        _tv_event_cond.notify_all()

def _notify_tv_listeners():
    with _tv_event_cond:
        _tv_event_cond.notify_all()

def run_tracked(cmd, procs, timeout):
    """Run a subprocess that cancel_session() can kill; returns (returncode, stdout bytes)."""
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    procs.add(p)
    try:
        out, _ = p.communicate(timeout=timeout)
        return p.returncode, out
    except subprocess.TimeoutExpired:
        p.kill()
        p.communicate()
        return -1, b""
    finally:
        procs.discard(p)

def cancel_session(info):
    """Stop a session and kill its running downloads at once, so they stop holding connections."""
    info["cancel_event"].set()
    info["active"] = False
    for p in list(info.get("procs", ())):
        try:
            p.kill()
        except OSError:
            pass

def _cache_put(cache, key, value, limit=200):
    """dict cache with a size limit (oldest entry dropped first)."""
    cache[key] = value
    while len(cache) > limit:
        cache.pop(next(iter(cache)))

_direct_sessions = {}
