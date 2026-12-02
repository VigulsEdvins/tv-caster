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
from caster import state, local_media, history, tv, links, streaming, casting, http_handler

for _m in (state, local_media, history, tv, links, streaming, casting, http_handler,):
    globals().update({k: v for k, v in vars(_m).items() if not k.startswith("__") and k != "current_session_id"})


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
