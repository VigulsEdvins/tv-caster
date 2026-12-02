"""Video files on the laptop: path resolution, search, browsing, probing, thumbnails."""
import hashlib
import os
import re
import subprocess
import urllib.error
import urllib.parse
import urllib.request
from caster.state import BASE_DIR, CACHE_DIR, get_ffmpeg

# Stream extractors
# ---------------- Local Video Support (Laptop) ----------------
LOCAL_VIDEO_EXTS = {".mp4", ".mkv", ".avi", ".webm", ".mov", ".ts", ".m4v", ".flv", ".wmv"}

def resolve_local_path(p):
    """Resolve relative or absolute local path or file:// URL on the laptop."""
    if not p:
        return None
    p = str(p).strip()
    if p.startswith("file://"):
        p = urllib.parse.unquote(p[7:])
    p = os.path.expanduser(p)
    candidates = [
        p,
        os.path.join(os.path.expanduser("~"), p),
        os.path.join(BASE_DIR, p),
        os.path.join(os.getcwd(), p),
    ]
    for c in candidates:
        if os.path.isfile(c):
            return os.path.abspath(c)
    return None

def is_local_file(p):
    """Check if path points to an existing file on the laptop."""
    return resolve_local_path(p) is not None

def probe_local_media(path):
    """Probe duration in seconds and audio streams from a local media file."""
    ff = get_ffmpeg()
    cmd = [ff, "-hide_banner", "-i", path]
    p = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, errors="ignore")
    out = p.stderr
    dur = 0.0
    m_dur = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", out)
    if m_dur:
        h, m, s = m_dur.groups()
        dur = int(h) * 3600 + int(m) * 60 + float(s)
    audio_tracks = []
    for m in re.finditer(r"Stream #\d+:(\d+)(?:\(([^)]+)\))?:\s*Audio:\s*([^,\n]+)", out):
        stream_idx, lang, codec = m.groups()
        label = lang or f"Track {len(audio_tracks)+1}"
        audio_tracks.append({
            "index": len(audio_tracks),
            "stream_index": int(stream_idx),
            "lang": lang or "",
            "label": label,
            "codec": codec.strip(),
        })
    return dur, audio_tracks

def get_or_generate_local_thumb(path, duration=0):
    """Generate and cache a video thumbnail frame; returns local URL."""
    if not path or not os.path.isfile(path):
        return ""
    try:
        st = os.stat(path)
        h = hashlib.md5(f"{path}_{st.st_mtime}_{st.st_size}".encode()).hexdigest()[:16]
        thumb_name = f"thumb_{h}.jpg"
        thumb_file = os.path.join(CACHE_DIR, thumb_name)
        if not os.path.exists(thumb_file):
            ss = min(15, max(1, int(duration * 0.1))) if duration > 0 else 5
            cmd = [get_ffmpeg(), "-y", "-ss", str(ss), "-i", path, "-vframes", "1", "-vf", "scale=480:-1", "-q:v", "3", thumb_file]
            subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10)
        if os.path.exists(thumb_file):
            return f"/api/thumb/{thumb_name}"
    except Exception:
        pass
    return ""

def search_local_videos(query):
    """Search common user directories for video files matching query."""
    q = (query or "").strip().lower()
    if len(q) < 2:
        return []
    home = os.path.expanduser("~")
    dirs_to_check = [
        home,
        os.path.join(home, "elga"),
        os.path.join(home, "Videos"),
        os.path.join(home, "Downloads"),
        os.path.join(home, "Desktop"),
        BASE_DIR,
    ]
    seen = set()
    results = []
    direct = resolve_local_path(query)
    if direct and os.path.isfile(direct):
        results.append({
            "id": direct,
            "title": os.path.basename(direct),
            "year": None,
            "type": "ноутбук",
            "cast": direct,
            "image": "",
            "is_local": True,
            "path": direct,
        })
        seen.add(direct)
    for d in dirs_to_check:
        if not os.path.isdir(d):
            continue
        try:
            for entry in os.scandir(d):
                if entry.is_file():
                    ext = os.path.splitext(entry.name)[1].lower()
                    if ext in LOCAL_VIDEO_EXTS and q in entry.name.lower():
                        p = entry.path
                        if p not in seen:
                            seen.add(p)
                            results.append({
                                "id": p,
                                "title": entry.name,
                                "year": None,
                                "type": "ноутбук",
                                "cast": p,
                                "image": "",
                                "is_local": True,
                                "path": p,
                            })
                elif entry.is_dir() and not entry.name.startswith("."):
                    try:
                        for sub in os.scandir(entry.path):
                            if sub.is_file():
                                ext = os.path.splitext(sub.name)[1].lower()
                                if ext in LOCAL_VIDEO_EXTS and (q in sub.name.lower() or q in entry.name.lower()):
                                    p = sub.path
                                    if p not in seen:
                                        seen.add(p)
                                        results.append({
                                            "id": p,
                                            "title": sub.name,
                                            "year": None,
                                            "type": f"ноутбук ({entry.name})",
                                            "cast": p,
                                            "image": "",
                                            "is_local": True,
                                            "path": p,
                                        })
                    except Exception:
                        pass
        except Exception:
            pass
        if len(results) >= 8:
            break
    return results[:8]

def browse_local_dir(dir_path=None):
    """List folders and video files for local file browsing."""
    home = os.path.expanduser("~")
    if not dir_path:
        dir_path = home
    else:
        dir_path = os.path.expanduser(dir_path.strip())
        if not os.path.isabs(dir_path):
            dir_path = os.path.abspath(os.path.join(home, dir_path))
    if not os.path.exists(dir_path) or not os.path.isdir(dir_path):
        dir_path = home
    dir_path = os.path.abspath(dir_path)
    quick_locations = [
        {"name": "Дом (~)", "path": home},
        {"name": "elga", "path": os.path.join(home, "elga")},
        {"name": "Видео", "path": os.path.join(home, "Videos")},
        {"name": "Загрузки", "path": os.path.join(home, "Downloads")},
        {"name": "tv-caster", "path": BASE_DIR},
    ]
    quick_locations = [q for q in quick_locations if os.path.isdir(q["path"])]
    folders = []
    files = []
    try:
        for entry in sorted(os.scandir(dir_path), key=lambda e: e.name.lower()):
            if entry.name.startswith("."):
                continue
            if entry.is_dir():
                folders.append({"name": entry.name, "path": entry.path})
            elif entry.is_file():
                ext = os.path.splitext(entry.name)[1].lower()
                if ext in LOCAL_VIDEO_EXTS:
                    try:
                        sz = entry.stat().st_size
                        sz_str = f"{sz / (1024*1024):.1f} MB" if sz < 1024*1024*1024 else f"{sz / (1024*1024*1024):.2f} GB"
                    except Exception:
                        sz_str = ""
                    files.append({
                        "name": entry.name,
                        "path": entry.path,
                        "size": sz_str,
                        "ext": ext,
                    })
    except Exception:
        pass
    parent = os.path.dirname(dir_path) if dir_path != "/" else None
    return {
        "ok": True,
        "current": dir_path,
        "parent": parent,
        "quick": quick_locations,
        "folders": folders,
        "files": files,
    }

def find_local_video_by_name(filename):
    """Find a video file by name in common user folders."""
    if not filename:
        return None
    name = os.path.basename(filename).strip().lower()
    home = os.path.expanduser("~")
    dirs = [
        home,
        os.path.join(home, "elga"),
        os.path.join(home, "Videos"),
        os.path.join(home, "Downloads"),
        os.path.join(home, "Desktop"),
        BASE_DIR,
    ]
    for d in dirs:
        if not os.path.isdir(d):
            continue
        try:
            for entry in os.scandir(d):
                if entry.is_file() and entry.name.lower() == name:
                    return os.path.abspath(entry.path)
                elif entry.is_dir() and not entry.name.startswith("."):
                    try:
                        for sub in os.scandir(entry.path):
                            if sub.is_file() and sub.name.lower() == name:
                                return os.path.abspath(sub.path)
                    except Exception:
                        pass
        except Exception:
            pass
    return None

def neighbor_local_video(path, delta):
    """Return next or previous video file in the same folder."""
    resolved = resolve_local_path(path)
    if not resolved:
        return None
    d = os.path.dirname(resolved)
    try:
        entries = sorted([
            os.path.join(d, e.name) for e in os.scandir(d)
            if e.is_file() and os.path.splitext(e.name)[1].lower() in LOCAL_VIDEO_EXTS
        ])
        if resolved in entries:
            idx = entries.index(resolved)
            target_idx = idx + delta
            if 0 <= target_idx < len(entries):
                return entries[target_idx]
    except Exception:
        pass
    return None
