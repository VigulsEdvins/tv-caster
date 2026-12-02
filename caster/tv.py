"""TV side: DLNA renderer discovery, the TV Caster Player app over ADB, play/pause/seek/volume/cast commands."""
import html
import json
import os
import re
import socket
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
import shutil
from caster import state
from caster.state import LOCAL_IP, SERVER_PORT, TV_IP, TV_PORT, TV_STATE_FILE, _issue_tv_command, active_sessions, app_state, cancel_session, hms_to_sec, sec_to_hms, session_lock, tv_player_state

TV = {
    "ip": TV_IP,
    "name": "TV",
    "online": True,
    "controls": {
        "AVTransport": {"url": f"http://{TV_IP}:{TV_PORT}/serviceControl/AVTransport",
                        "type": "urn:schemas-upnp-org:service:AVTransport:1"},
        "RenderingControl": {"url": f"http://{TV_IP}:{TV_PORT}/serviceControl/RenderingControl",
                             "type": "urn:schemas-upnp-org:service:RenderingControl:1"},
    },
}
tv_lock = threading.Lock()
_last_discover = 0.0

def _localname(tag):
    return tag.rsplit('}', 1)[-1]

def ssdp_search(timeout=3.0):
    """Return {ip: location_url} for UPnP MediaRenderers on the LAN."""
    found = {}
    msg = ("M-SEARCH * HTTP/1.1\r\nHOST: 239.255.255.250:1900\r\nMAN: \"ssdp:discover\"\r\n"
           "MX: 2\r\nST: urn:schemas-upnp-org:device:MediaRenderer:1\r\n\r\n").encode()
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
    try:
        sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 2)
        try:
            sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, socket.inet_aton(LOCAL_IP))
        except OSError:
            pass
        sock.settimeout(0.5)
        for _ in range(2):
            sock.sendto(msg, ("239.255.255.250", 1900))
        end = time.time() + timeout
        while time.time() < end:
            try:
                data, addr = sock.recvfrom(65535)
            except socket.timeout:
                continue
            m = re.search(r'(?im)^location:\s*(\S+)', data.decode('utf-8', 'ignore'))
            if m:
                found[addr[0]] = m.group(1)
    except OSError as e:
        print("SSDP error:", e)
    finally:
        sock.close()
    return found

def describe_renderer(ip, location):
    req = urllib.request.Request(location, headers={"User-Agent": "tv-caster"})
    with urllib.request.urlopen(req, timeout=4) as r:
        root = ET.fromstring(r.read())
    name = ip
    base = location
    controls = {}
    for el in root.iter():
        tag = _localname(el.tag)
        if tag == "friendlyName" and el.text and name == ip:
            name = el.text.strip()
        elif tag == "URLBase" and el.text:
            base = el.text.strip()
        elif tag == "service":
            st = cu = None
            for ch in el:
                if _localname(ch.tag) == "serviceType":
                    st = (ch.text or "").strip()
                elif _localname(ch.tag) == "controlURL":
                    cu = (ch.text or "").strip()
            for wanted in ("AVTransport", "RenderingControl"):
                if st and cu and f":service:{wanted}:" in st:
                    controls[wanted] = {"url": urllib.parse.urljoin(base, cu), "type": st}
    return {"ip": ip, "name": name, "controls": controls}

def discover_renderers():
    devices = []
    for ip, loc in ssdp_search().items():
        try:
            dev = describe_renderer(ip, loc)
            if "AVTransport" in dev["controls"]:
                devices.append(dev)
        except Exception as e:
            print("Renderer description failed for", ip, e)
    return devices

PLAYER_NAME = "TV Caster Player"

def player_device():
    """The Android TV box that runs the player app: it has no UPnP, so it is found by its open ADB port instead."""
    ip = _adb_host.get("ip") or TV_IP
    try:
        socket.create_connection((ip, 5555), timeout=1).close()
    except OSError:
        return None
    return {"ip": ip, "name": PLAYER_NAME, "player": True,
            "controls": {"AVTransport": {"url": f"http://{ip}:{TV_PORT}/serviceControl/AVTransport",
                                         "type": "urn:schemas-upnp-org:service:AVTransport:1"},
                         "RenderingControl": {"url": f"http://{ip}:{TV_PORT}/serviceControl/RenderingControl",
                                              "type": "urn:schemas-upnp-org:service:RenderingControl:1"}}}

def list_tvs(devices=None):
    """UPnP renderers plus the player box, so the picker offers the device that actually shows the video."""
    devices = list(refresh_tv() if devices is None else devices)
    box = player_device()
    if box and all(d["ip"] != box["ip"] for d in devices):
        devices.append(box)
    return devices

def select_tv(dev):
    with tv_lock:
        TV["ip"] = dev["ip"]
        TV["name"] = dev["name"]
        TV["controls"] = dev["controls"]
        TV["player"] = bool(dev.get("player"))
        TV["online"] = True
    try:
        with open(TV_STATE_FILE, "w") as f:
            json.dump({"ip": dev["ip"], "name": dev["name"], "controls": dev["controls"], "player": TV["player"]}, f, indent=2)
    except OSError:
        pass

def refresh_tv(prefer_ip=None):
    """Re-run discovery; keep the current/saved TV if it still answers, else pick the only one found."""
    global _last_discover
    _last_discover = time.time()
    devices = discover_renderers()
    want = prefer_ip or TV["ip"]
    for dev in devices:
        if dev["ip"] == want:
            select_tv(dev)
            return devices
    if TV.get("player") and want == TV["ip"]:
        return devices  # the chosen player box has no UPnP: do not swap it for the only renderer found
    if len(devices) == 1:
        select_tv(devices[0])
    return devices

def _load_saved_tv():
    try:
        with open(TV_STATE_FILE) as f:
            saved = json.load(f)
        if saved.get("controls", {}).get("AVTransport"):
            TV.update({"ip": saved["ip"], "name": saved.get("name", saved["ip"]), "controls": saved["controls"],
                       "player": bool(saved.get("player"))})
    except Exception:
        pass

def _note_tv_failure():
    TV["online"] = False
    if time.time() - _last_discover > 30:
        threading.Thread(target=refresh_tv, daemon=True).start()

_load_saved_tv()

# DLNA SOAP Helpers
def soap_call(service, action, body_xml):
    with tv_lock:
        ctl = TV["controls"].get(service)
    if not ctl:
        return f"TV has no {service} control"
    soap = f'''<?xml version="1.0" encoding="utf-8"?>
<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" s:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/">
  <s:Body>
    <u:{action} xmlns:u="{ctl["type"]}">
      {body_xml}
    </u:{action}>
  </s:Body>
</s:Envelope>'''
    headers = {
        'Content-Type': 'text/xml; charset="utf-8"',
        'SOAPAction': f'"{ctl["type"]}#{action}"'
    }
    req = urllib.request.Request(ctl["url"], data=soap.encode('utf-8'), headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            TV["online"] = True
            return r.read().decode('utf-8', errors='ignore')
    except urllib.error.HTTPError as e:
        TV["online"] = True  # the TV answered, it just rejected this action
        return str(e)
    except Exception as e:
        _note_tv_failure()
        return str(e)

_last_adb_launch_ts = 0.0
_adb_host = {}
_adb_launch_lock = threading.Lock()

def adb_launch_tv_player(force=False):
    """If adb is installed and connected to TV['ip'], wake screen and bring TV Caster Player to foreground."""
    global _last_adb_launch_ts
    with _adb_launch_lock:
        now = time.time()
        if not force and (now - _last_adb_launch_ts) < 8.0:
            return
        _last_adb_launch_ts = now
    adb_bin = shutil.which("adb") or os.path.expanduser("~/.local/bin/adb")
    if not adb_bin or not os.path.exists(adb_bin):
        return
    server_url = f"http://{LOCAL_IP}:{SERVER_PORT}/tv"
    try:
        # the UPnP renderer (TV["ip"]) is not always the box that runs the player app: try the last working host, then both
        target = None
        for ip in dict.fromkeys(filter(None, [_adb_host.get("ip"), TV.get("ip"), TV_IP])):
            try:
                out = subprocess.run([adb_bin, "connect", f"{ip}:5555"], capture_output=True, text=True, timeout=3).stdout
            except subprocess.TimeoutExpired:
                continue
            if "connected to" in out:
                target = f"{ip}:5555"
                _adb_host["ip"] = ip
                break
        if not target:
            print("ADB launch error: no host answered on :5555", flush=True)
            return
        subprocess.run([adb_bin, "-s", target, "shell", "date", f"@{int(time.time())}"], capture_output=True, timeout=5)
        subprocess.run([adb_bin, "-s", target, "shell", "input", "keyevent", "KEYCODE_WAKEUP"], capture_output=True, timeout=5)
        subprocess.run(
            [
                adb_bin, "-s", target, "shell", "am", "start",
                "-a", "android.intent.action.MAIN",
                "-c", "android.intent.category.LEANBACK_LAUNCHER",
                "-f", "0x10200000",
                "-n", "com.tvcaster.player/.MainActivity",
                "-e", "server_url", server_url,
            ],
            capture_output=True,
            timeout=8,
        )
    except Exception as e:
        print("ADB launch error:", e, flush=True)

def tv_stop():
    tv_player_state["state"] = "STOPPED"
    _issue_tv_command("stop")
    if not tv_player_state.get("use_custom_player", True):
        return soap_call("AVTransport", "Stop", "<InstanceID>0</InstanceID>")
    return "OK"

def tv_play():
    tv_player_state["state"] = "PLAYING"
    _issue_tv_command("play")
    if not tv_player_state.get("use_custom_player", True):
        return soap_call("AVTransport", "Play", "<InstanceID>0</InstanceID><Speed>1</Speed>")
    return "OK"

def tv_pause():
    tv_player_state["state"] = "PAUSED_PLAYBACK"
    _issue_tv_command("pause")
    if not tv_player_state.get("use_custom_player", True):
        return soap_call("AVTransport", "Pause", "<InstanceID>0</InstanceID>")
    return "OK"

def tv_seek(target_time): # HH:MM:SS or seconds
    sec = hms_to_sec(target_time) if isinstance(target_time, str) and ":" in target_time else float(target_time or 0)
    tv_player_state["position"] = max(0.0, float(sec))
    _issue_tv_command("seek", target=tv_player_state["position"])
    if not tv_player_state.get("use_custom_player", True):
        hms = target_time if isinstance(target_time, str) and ":" in target_time else sec_to_hms(int(sec))
        return soap_call("AVTransport", "Seek", f"<InstanceID>0</InstanceID><Unit>REL_TIME</Unit><Target>{hms}</Target>")
    return "OK"

def _adb_volume_steps(steps):
    """Native player has no volume API and Android 7 has no `media volume`: press the volume keys on the box."""
    adb_bin = shutil.which("adb") or os.path.expanduser("~/.local/bin/adb")
    ip = _adb_host.get("ip") or TV.get("ip") or TV_IP
    if not steps or not adb_bin or not ip:
        return
    key = "24" if steps > 0 else "25"  # KEYCODE_VOLUME_UP / DOWN
    cmd = "input keyevent " + " ".join([key] * min(abs(steps), 15))
    try:
        subprocess.run([adb_bin, "-s", f"{ip}:5555", "shell", cmd], capture_output=True, timeout=15)
    except Exception as e:
        print(f"ADB volume error: {e}", flush=True)

def tv_set_volume(vol):
    vol = max(0, min(100, int(vol)))
    old = tv_player_state.get("volume", 80)
    tv_player_state["volume"] = vol
    _issue_tv_command("volume", target=vol)
    if tv_player_state.get("use_custom_player", True):
        # shortcut: 15 system steps tracked from our last value, drifts if the TV remote is used; upgrade = AndroidBridge.setVolume
        threading.Thread(target=_adb_volume_steps, args=(round(vol * 15 / 100) - round(old * 15 / 100),), daemon=True).start()
    if not tv_player_state.get("use_custom_player", True):
        return soap_call("RenderingControl", "SetVolume", f"<InstanceID>0</InstanceID><Channel>Master</Channel><DesiredVolume>{vol}</DesiredVolume>")
    return "OK"

def tv_get_volume():
    if tv_player_state.get("use_custom_player", True):
        return int(tv_player_state.get("volume", 80))
    res = soap_call("RenderingControl", "GetVolume", "<InstanceID>0</InstanceID><Channel>Master</Channel>")
    m = re.search(r'<CurrentVolume>(\d+)</CurrentVolume>', res)
    return int(m.group(1)) if m else 50

def tv_cast_url(stream_url, title="Media Stream"):
    with session_lock:
        for sid, sinfo in list(active_sessions.items()):
            if sid != state.current_session_id and sinfo.get("active"):
                cancel_session(sinfo)
    info = active_sessions.get(state.current_session_id) or {}
    start_pos = float(info.get("start_at") or 0)
    stream_offset = float(info.get("stream_offset") or 0)
    tv_player_state["stream_url"] = stream_url
    tv_player_state["title"] = title
    tv_player_state["session_id"] = state.current_session_id
    tv_player_state["state"] = "PLAYING"
    tv_player_state["position"] = start_pos
    tv_player_state["last_load_ts"] = time.time()
    if (tv_player_state.get("pending_seek") or {}).get("sid") != state.current_session_id:
        tv_player_state.pop("pending_seek", None)  # a seek sent for this cast while it was being extracted still applies
    _issue_tv_command("load", target={
        "url": stream_url,
        "title": title,
        "session_id": state.current_session_id,
        "start_at": start_pos,
        "stream_offset": stream_offset,
        "speed": (app_state.get("opts") or {}).get("speed", "1.0x"),
    })
    if tv_player_state.get("use_custom_player", True):
        threading.Thread(target=adb_launch_tv_player, daemon=True).start()
        return
    tv_stop()
    time.sleep(0.3)
    if ".m3u8" in stream_url:
        proto_mime = "application/vnd.apple.mpegurl"
    elif ".mp4" in stream_url:
        proto_mime = "video/mp4"
    else:
        proto_mime = "video/mp2t"
    didl = f'''<DIDL-Lite xmlns="urn:schemas-upnp-org:metadata-1-0/DIDL-Lite/" xmlns:dc="http://purl.org/dc/elements/1.1/" xmlns:upnp="urn:schemas-upnp-org:metadata-1-0/upnp/">
<item id="1" parentID="0" restricted="1">
<dc:title>{html.escape(title)}</dc:title>
<upnp:class>object.item.videoItem</upnp:class>
<res protocolInfo="http-get:*:{proto_mime}:*">{html.escape(stream_url)}</res>
</item>
</DIDL-Lite>'''
    body = f'''<InstanceID>0</InstanceID>
<CurrentURI>{html.escape(stream_url)}</CurrentURI>
<CurrentURIMetaData>{html.escape(didl)}</CurrentURIMetaData>'''
    soap_call("AVTransport", "SetAVTransportURI", body)
    time.sleep(0.4)
    soap_call("AVTransport", "Play", "<InstanceID>0</InstanceID><Speed>1</Speed>")

def tv_get_position():
    if tv_player_state.get("use_custom_player", True):
        return {
            "state": tv_player_state.get("state", "STOPPED"),
            "rel_time": sec_to_hms(int(tv_player_state.get("position") or 0)),
            "duration": sec_to_hms(int(tv_player_state.get("duration") or 0)),
        }
    res = soap_call("AVTransport", "GetPositionInfo", "<InstanceID>0</InstanceID>")
    rel_m = re.search(r'<RelTime>([^<]+)</RelTime>', res)
    dur_m = re.search(r'<TrackDuration>([^<]+)</TrackDuration>', res)
    rel = rel_m.group(1) if rel_m else "00:00:00"
    dur = dur_m.group(1) if dur_m else "00:00:00"

    t_res = soap_call("AVTransport", "GetTransportInfo", "<InstanceID>0</InstanceID>")
    state_m = re.search(r'<CurrentTransportState>([^<]+)</CurrentTransportState>', t_res)
    state = state_m.group(1) if state_m else "STOPPED"
    return {"state": state, "rel_time": rel, "duration": dur}
