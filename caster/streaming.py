"""Getting media to the TV through media_cache/: live ffmpeg remux, full downloads, range proxies."""
import concurrent.futures
import hashlib
import http.cookiejar
import http.server
import os
import re
import socketserver
import struct
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from extractors.tools import YT_DLP_BASE
from extractors.net import get_clean_ip, curl_fetch, curl_fetch_bytes, resolve_redirects, DL_HEADERS
from extractors.nextembed import parse_master, media_segments
from extractors.net import urlopen_fast
from caster import state
from caster.state import CACHE_DIR, LOCAL_IP, SERVER_PORT, _notify_tv_listeners, active_sessions, app_state, get_ffmpeg, hms_to_sec, phase, run_tracked, sec_to_hms, set_error, tv_player_state
from caster.local_media import probe_local_media
from caster.tv import tv_cast_url, tv_get_position, tv_seek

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
