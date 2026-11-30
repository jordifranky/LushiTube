import base64
import json
import os
import re
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import traceback
import uuid
from importlib import metadata as importlib_metadata
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse
from urllib.request import Request, urlopen

from flask import Flask, jsonify, render_template, request, send_file
import requests
from werkzeug.utils import secure_filename
import yt_dlp

app = Flask(__name__)
app.config['MAX_CONTENT_LENGTH'] = 500 * 1024 * 1024  # 500 MB max upload

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DOWNLOAD_FOLDER = os.path.join(BASE_DIR, 'descargas')
CONVERT_FOLDER = os.path.join(BASE_DIR, 'conversiones')
os.makedirs(DOWNLOAD_FOLDER, exist_ok=True)
os.makedirs(CONVERT_FOLDER, exist_ok=True)

DESKTOP_USER_AGENT = (
    'Mozilla/5.0 (Windows NT 10.0; Win64; x64) '
    'AppleWebKit/537.36 (KHTML, like Gecko) '
    'Chrome/134.0.0.0 Safari/537.36'
)

TIKWM_API_URL = 'https://www.tikwm.com/api/'
POT_PROVIDER_URL = os.environ.get('POT_PROVIDER_URL', 'http://127.0.0.1:4416').strip() or 'http://127.0.0.1:4416'
YOUTUBE_POT_CLIENTS = ['mweb', 'web', 'tv']

TEMP_FILE_TTL_SECONDS = 15 * 60  # 15 minutes
CLEANUP_SWEEP_INTERVAL_SECONDS = 5 * 60  # Sweep every 5 minutes

VIDEO_EXTENSIONS = {
    'mp4', 'mkv', 'mov', 'webm', 'avi',
    'wmv', 'flv', 'ts', 'mts', 'm2ts', 'm4v', '3gp', 'ogv', 'mpg', 'mpeg',
}
AUDIO_EXTENSIONS = {
    'mp3', 'wav', 'flac', 'm4a', 'ogg',
    'oga', 'opus', 'aac', 'wma', 'aiff', 'aif', 'ac3', 'amr', 'mp2', 'mka',
}
IMAGE_EXTENSIONS = {'jpg', 'jpeg', 'png', 'webp'}
ALLOWED_CONVERT_TARGETS = {'mp3', 'wav', 'flac', 'm4a', 'mp4'}

progress_data = {}
convert_progress = {}
_state_lock = threading.Lock()
_cookies_lock = threading.Lock()


# ===== UTILIDADES GENERALES Y LIMPIEZA =====
def _set_progress(store, uid, payload):
    if not uid:
        return
    data = dict(payload)
    data['_updated_at'] = time.time()
    with _state_lock:
        store[uid] = data


def _get_progress(store, uid, default):
    with _state_lock:
        raw = store.get(uid)
    if not raw:
        return default
    return {k: v for k, v in raw.items() if k != '_updated_at'}


def _human_bytes(value):
    try:
        value = float(value or 0)
    except (TypeError, ValueError):
        return ''
    if value <= 0:
        return ''
    units = ['B', 'KB', 'MB', 'GB']
    size = value
    for unit in units:
        if size < 1024 or unit == units[-1]:
            return f'{size:.1f} {unit}' if unit != 'B' else f'{int(size)} B'
        size /= 1024
    return ''


def _eta_text(seconds):
    try:
        seconds = max(0, int(float(seconds)))
    except (TypeError, ValueError):
        return ''
    minutes, secs = divmod(seconds, 60)
    hours, minutes = divmod(minutes, 60)
    if hours:
        return f'{hours:d}:{minutes:02d}:{secs:02d}'
    return f'{minutes:02d}:{secs:02d}'


def _format_duration(seconds):
    try:
        total = max(0, int(float(seconds or 0)))
    except (TypeError, ValueError):
        return '--:--'
    if total <= 0:
        return '--:--'
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return f'{hours:d}:{minutes:02d}:{secs:02d}'
    return f'{minutes:02d}:{secs:02d}'


def _remove_path_safe(path):
    """Elimina un archivo o carpeta sin lanzar excepciones, con reintento breve en Windows."""
    if not path:
        return
    for attempt in range(4):
        try:
            if os.path.isdir(path):
                shutil.rmtree(path, ignore_errors=False)
            elif os.path.isfile(path):
                os.remove(path)
            return
        except FileNotFoundError:
            return
        except OSError:
            if attempt < 3:
                time.sleep(0.5 * (attempt + 1))


class _AutoCleanFile:
    """Wrapper de archivo para send_file que elimina el directorio temporal al cerrarse."""

    def __init__(self, filepath, cleanup_path):
        self._fh = open(filepath, 'rb')
        self._cleanup_path = cleanup_path
        self._cleaned = False

    def read(self, size=-1):
        return self._fh.read(size)

    def seek(self, offset, whence=os.SEEK_SET):
        return self._fh.seek(offset, whence)

    def tell(self):
        return self._fh.tell()

    def close(self):
        try:
            self._fh.close()
        finally:
            if not self._cleaned:
                self._cleaned = True
                _remove_path_safe(self._cleanup_path)


def _send_file_and_cleanup(filepath, download_name, cleanup_path):
    """Envía el archivo vía send_file en streaming y borra sus temporales al cerrar."""
    fh = _AutoCleanFile(filepath, cleanup_path)
    try:
        response = send_file(fh, as_attachment=True, download_name=download_name)
    except Exception:
        fh.close()
        raise
    response.call_on_close(fh.close)
    return response


def _sweep_expired_files(max_age_seconds=TEMP_FILE_TTL_SECONDS):
    """Elimina archivos y carpetas con más de 15 minutos en descargas/ y conversiones/."""
    now = time.time()
    for folder in (DOWNLOAD_FOLDER, CONVERT_FOLDER):
        if not os.path.isdir(folder):
            continue
        try:
            entries = list(os.scandir(folder))
        except OSError:
            continue
        for entry in entries:
            try:
                mtime = entry.stat().st_mtime
                if (now - mtime) > max_age_seconds:
                    _remove_path_safe(entry.path)
            except OSError:
                continue

    # Purga de estado en memoria para evitar fugas con el tiempo.
    with _state_lock:
        for store in (progress_data, convert_progress):
            stale_keys = [
                k for k, v in store.items()
                if (now - v.get('_updated_at', now)) > max_age_seconds
            ]
            for key in stale_keys:
                store.pop(key, None)


def _start_periodic_cleanup():
    def _loop():
        while True:
            time.sleep(CLEANUP_SWEEP_INTERVAL_SECONDS)
            try:
                _sweep_expired_files()
            except Exception as exc:
                app.logger.warning('Error en limpieza periódica: %s', exc)

    thread = threading.Thread(target=_loop, daemon=True, name='temp-cleanup')
    thread.start()


_start_periodic_cleanup()


# ===== DETECCIÓN DE RUNTIME JS, PO TOKEN Y COOKIES =====
def _version_tuple(text):
    nums = re.findall(r'\d+', text or '')
    return tuple(int(x) for x in nums[:3])


def _runtime_path(name):
    path = shutil.which(name)
    if path:
        return path

    if os.name == 'nt':
        home = os.path.expanduser('~')
        local = os.environ.get('LOCALAPPDATA', '')
        candidates = {
            'deno': [
                os.path.join(home, '.deno', 'bin', 'deno.exe'),
                os.path.join(local, 'Programs', 'deno', 'deno.exe'),
            ],
            'node': [
                os.path.join(os.environ.get('ProgramFiles', r'C:\Program Files'), 'nodejs', 'node.exe'),
                os.path.join(local, 'Programs', 'nodejs', 'node.exe'),
            ],
        }.get(name, [])
        for candidate in candidates:
            if candidate and os.path.isfile(candidate):
                return candidate
    return None


def detect_js_runtimes():
    runtimes = {}

    deno = _runtime_path('deno')
    if deno:
        try:
            out = subprocess.run([deno, '--version'], capture_output=True, text=True, timeout=3).stdout
            first = out.splitlines()[0] if out else ''
            if _version_tuple(first) >= (2, 0, 0):
                runtimes['deno'] = {'path': deno}
        except Exception:
            pass

    node = _runtime_path('node')
    if node:
        try:
            out = subprocess.run([node, '--version'], capture_output=True, text=True, timeout=3).stdout.strip()
            if _version_tuple(out) >= (20, 0, 0):
                runtimes['node'] = {'path': node}
        except Exception:
            pass

    return runtimes


JS_RUNTIMES = detect_js_runtimes()


def _pot_server_available(host='127.0.0.1', port=4416):
    try:
        with socket.create_connection((host, port), timeout=0.35):
            return True
    except OSError:
        return False


def _po_provider_config():
    try:
        importlib_metadata.version('bgutil-ytdlp-pot-provider')
    except Exception:
        return False
    return _pot_server_available()


def get_youtube_cookies_path():
    """
    Decodifica YOUTUBE_COOKIES_B64 en /tmp/cookies.txt (o temp dir en Windows)
    si la variable de entorno está presente. También soporta un archivo local cookies.txt.
    """
    b64_value = (os.environ.get('YOUTUBE_COOKIES_B64') or '').strip()
    if b64_value:
        target = '/tmp/yt_cookies.txt' if os.name != 'nt' else os.path.join(tempfile.gettempdir(), 'yt_cookies.txt')
        with _cookies_lock:
            try:
                cleaned = re.sub(r'\s+', '', b64_value)
                padding = (-len(cleaned)) % 4
                raw_bytes = base64.b64decode(cleaned + ('=' * padding))
                if raw_bytes.strip():
                    with open(target, 'wb') as fh:
                        fh.write(raw_bytes)
                    if os.name != 'nt':
                        try:
                            os.chmod(target, 0o600)
                        except OSError:
                            pass
                    return target
            except Exception as exc:
                app.logger.warning('No se pudo decodificar YOUTUBE_COOKIES_B64: %s', exc)
                return None

    env_file = (os.environ.get('YOUTUBE_COOKIES_FILE') or '').strip()
    if env_file and os.path.isfile(env_file):
        return env_file

    local_cookies = os.path.join(BASE_DIR, 'cookies.txt')
    if os.path.isfile(local_cookies):
        return local_cookies

    return None


# Materializa cookies al arrancar si la variable está configurada.
YOUTUBE_COOKIES_READY = bool(get_youtube_cookies_path())


# ===== DETECCIÓN Y NORMALIZACIÓN POR PLATAFORMA =====
def is_valid_public_url(value):
    try:
        parsed = urlparse((value or '').strip())
        return parsed.scheme in {'http', 'https'} and bool(parsed.netloc)
    except ValueError:
        return False


def detect_platform(url):
    try:
        host = (urlparse((url or '').strip()).hostname or '').lower()
    except ValueError:
        return 'generic'

    if host == 'youtu.be' or host.endswith('youtube.com') or host.endswith('youtube-nocookie.com'):
        return 'youtube'
    if host.endswith('soundcloud.com') or host == 'snd.sc':
        return 'soundcloud'
    if (
        host in {'tiktok.com', 'vt.tiktok.com', 'vm.tiktok.com', 'tiktokv.com'}
        or host.endswith('.tiktok.com')
        or host.endswith('.tiktokv.com')
    ):
        return 'tiktok'
    if host.endswith('instagram.com') or host == 'instagr.am':
        return 'instagram'
    if host.endswith('facebook.com') or host == 'fb.watch' or host.endswith('.fb.watch') or host == 'fb.com':
        return 'facebook'
    return 'generic'


def _resolve_short_redirect(url, timeout=8):
    """Resuelve redirecciones de enlaces cortos (on.soundcloud.com, fb.watch, /share/) de forma segura."""
    try:
        req = Request(
            url,
            headers={
                'User-Agent': DESKTOP_USER_AGENT,
                'Accept-Language': 'es-ES,es;q=0.9,en;q=0.8',
            },
        )
        with urlopen(req, timeout=timeout) as resp:
            final_url = resp.geturl()
            if final_url and is_valid_public_url(final_url):
                return final_url
    except Exception:
        pass
    return url


def _strip_tracking_params(url, keep_params=None):
    parsed = urlparse(url)
    drop_prefixes = ('utm_', '__cft__', '__tn__', 'fb_', 'ref_')
    drop_exact = {
        'fbclid', 'mibextid', 'rdid', 'share_url', 'sfnsn', 'ref',
        'app', 'si', 'feature', 'pp', 'igsh', 'igshid', 'is_from_webapp',
        'sender_device', 'sender_web_id', '_r', 't',
    }
    filtered = []
    for k, v in parse_qsl(parsed.query, keep_blank_values=False):
        kl = k.lower()
        if keep_params is not None:
            if kl in keep_params:
                filtered.append((k, v))
        else:
            if kl in drop_exact or kl.startswith(drop_prefixes):
                continue
            filtered.append((k, v))
    return urlunparse(parsed._replace(query=urlencode(filtered, doseq=True), fragment=''))


def _extract_youtube_video_id(url):
    """Extrae el ID de 11 caracteres de cualquier URL de video de YouTube."""
    parsed = urlparse(url)
    host = (parsed.hostname or '').lower()
    path_parts = [p for p in (parsed.path or '').split('/') if p]

    candidate = None
    if host == 'youtu.be' and path_parts:
        candidate = path_parts[0]
    elif path_parts and path_parts[0] in {'shorts', 'embed', 'live', 'v'} and len(path_parts) >= 2:
        candidate = path_parts[1]
    else:
        query_params = dict(parse_qsl(parsed.query, keep_blank_values=False))
        candidate = query_params.get('v')

    if candidate and re.fullmatch(r'[A-Za-z0-9_-]{11}', candidate):
        return candidate
    return None


def normalize_platform_url(url, platform):
    cleaned = (url or '').strip()
    if platform == 'youtube':
        video_id = _extract_youtube_video_id(cleaned)
        if video_id:
            return f'https://www.youtube.com/watch?v={video_id}'
        return _strip_tracking_params(cleaned)

    if platform == 'facebook':
        parsed = urlparse(cleaned)
        host = (parsed.hostname or '').lower()
        path = parsed.path or ''
        if host == 'fb.watch' or host.endswith('.fb.watch') or '/share/' in path:
            cleaned = _resolve_short_redirect(cleaned)
        parsed = urlparse(cleaned)
        # Normaliza m.facebook.com / web.facebook.com -> www.facebook.com
        if (parsed.hostname or '').lower() in {'m.facebook.com', 'mbasic.facebook.com', 'web.facebook.com', 'facebook.com'}:
            parsed = parsed._replace(netloc='www.facebook.com')
            cleaned = urlunparse(parsed)
        return _strip_tracking_params(cleaned, keep_params={'v', 'story_fbid', 'id', 'set'})

    if platform == 'soundcloud':
        parsed = urlparse(cleaned)
        host = (parsed.hostname or '').lower()
        if host in {'on.soundcloud.com', 'snd.sc'}:
            cleaned = _resolve_short_redirect(cleaned)
        return _strip_tracking_params(cleaned)

    return cleaned


# ===== CONFIGURACIÓN INDEPENDIENTE DE YT-DLP POR PLATAFORMA =====
def _common_ydl_opts(progress_hooks=None, postprocessor_hooks=None, job_dir=None):
    opts = {
        'quiet': True,
        'no_warnings': True,
        'noplaylist': True,
        'retries': 3,
        'fragment_retries': 3,
        'file_access_retries': 2,
        'socket_timeout': 25,
    }
    if job_dir:
        opts['outtmpl'] = os.path.join(job_dir, '%(title).60s_[%(id)s].%(ext)s')
        opts['windowsfilenames'] = True
    if progress_hooks:
        opts['progress_hooks'] = progress_hooks
    if postprocessor_hooks:
        opts['postprocessor_hooks'] = postprocessor_hooks
    return opts


def _apply_format_opts(opts, formato, audio_only_source=False):
    if formato == 'mp3':
        opts.update({
            'format': 'bestaudio[acodec!=none]/bestaudio/best',
            'postprocessors': [{
                'key': 'FFmpegExtractAudio',
                'preferredcodec': 'mp3',
                'preferredquality': '320',
            }],
        })
    elif formato == 'wav':
        opts.update({
            'format': 'bestaudio[acodec!=none]/bestaudio/best',
            'postprocessors': [{
                'key': 'FFmpegExtractAudio',
                'preferredcodec': 'wav',
            }],
            'postprocessor_args': {
                'extractaudio': ['-ar', '44100', '-ac', '2', '-c:a', 'pcm_s16le'],
            },
        })
    elif not audio_only_source:
        opts.update({
            'format': 'bv*[ext=mp4]+ba[ext=m4a]/bv*+ba/b[ext=mp4]/b',
            'merge_output_format': 'mp4',
            'postprocessors': [{
                'key': 'FFmpegVideoRemuxer',
                'preferedformat': 'mp4',
            }],
        })
    return opts


def build_youtube_ydl_opts(formato=None, profile=None, skip_download=False, **kwargs):
    """Configuración exclusiva para YouTube (PO Token local + Node.js + ejs:github, cookies solo como respaldo)."""
    opts = _common_ydl_opts(**kwargs)
    js_runtimes = {'node': dict(JS_RUNTIMES['node'])} if 'node' in JS_RUNTIMES else {'node': {}}
    if 'deno' in JS_RUNTIMES:
        js_runtimes['deno'] = dict(JS_RUNTIMES['deno'])
    opts['js_runtimes'] = js_runtimes
    opts['remote_components'] = ['ejs:github']

    # Por defecto usa el proveedor local de PO Token con clientes ['mweb', 'web', 'tv'].
    default_extractor_args = {
        'youtube': {'player_client': list(YOUTUBE_POT_CLIENTS)},
    }
    if _po_provider_config():
        default_extractor_args['youtubepot-bgutilhttp'] = {'base_url': [POT_PROVIDER_URL]}
    opts['extractor_args'] = default_extractor_args

    cookie_path = get_youtube_cookies_path()
    # YOUTUBE_COOKIES_B64 se mantiene solo como respaldo opcional si existe y el perfil lo habilita.
    use_cookies = bool(cookie_path) and (bool(profile) and profile.get('allow_cookies', False))
    if use_cookies:
        opts['cookiefile'] = cookie_path

    if skip_download:
        # En /info no forzamos ningún formato estricto; solo extraemos metadata.
        opts['skip_download'] = True
    else:
        opts['check_formats'] = 'selected'
        if formato:
            _apply_format_opts(opts, formato)

    if profile:
        if profile.get('format') and not skip_download:
            opts['format'] = profile['format']
        if profile.get('extractor_args'):
            opts['extractor_args'] = profile['extractor_args']
        if profile.get('concurrent_fragment_downloads'):
            opts['concurrent_fragment_downloads'] = profile['concurrent_fragment_downloads']

    return opts


YOUTUBE_CLIENT_FALLBACK = ['mweb', 'web', 'tv', 'android_vr']


def _youtube_attempts(formato=None, skip_download=False):
    """
    Intentos para YouTube:
    1) Sin cookies usando PO Token local (http://127.0.0.1:4416) con clientes ['mweb', 'web', 'tv'].
    2) Respaldo individual por cliente (con PO Token si está disponible).
    3) Respaldo opcional con YOUTUBE_COOKIES_B64 únicamente si existe.
    """
    attempts = []
    pot_ready = _po_provider_config()
    has_cookies = bool(get_youtube_cookies_path())

    if pot_ready:
        attempts.append({
            'name': 'po-token-no-cookies',
            'label': 'Verificando reproducción segura con YouTube…',
            'detail': 'Usando PO Token local (mweb, web, tv) sin cookies.',
            'allow_cookies': False,
            'extractor_args': {
                'youtube': {'player_client': list(YOUTUBE_POT_CLIENTS)},
                'youtubepot-bgutilhttp': {'base_url': [POT_PROVIDER_URL]},
            },
        })

    for client in YOUTUBE_CLIENT_FALLBACK:
        extractor_args = {'youtube': {'player_client': [client]}}
        if pot_ready and client in YOUTUBE_POT_CLIENTS:
            extractor_args['youtubepot-bgutilhttp'] = {'base_url': [POT_PROVIDER_URL]}
        attempts.append({
            'name': f'client-{client}',
            'label': f'Probando cliente de YouTube: {client}…',
            'detail': 'Cambiando de cliente para evitar bloqueos.',
            'allow_cookies': False,
            'extractor_args': extractor_args,
        })

    if has_cookies:
        cookie_extractor_args = {'youtube': {'player_client': list(YOUTUBE_POT_CLIENTS)}}
        if pot_ready:
            cookie_extractor_args['youtubepot-bgutilhttp'] = {'base_url': [POT_PROVIDER_URL]}
        attempts.append({
            'name': 'po-token-cookies-backup',
            'label': 'Reintentando con respaldo de sesión configurado…',
            'detail': 'Usando YOUTUBE_COOKIES_B64 como respaldo opcional.',
            'allow_cookies': True,
            'extractor_args': cookie_extractor_args,
        })

    return attempts


def build_soundcloud_ydl_opts(formato=None, skip_download=False, **kwargs):
    """
    Configuración dedicada para SoundCloud.
    Sin extractor_args de YouTube, sin opciones de video, solo mejor audio con FFmpeg.
    """
    opts = _common_ydl_opts(**kwargs)
    opts['http_headers'] = {
        'User-Agent': DESKTOP_USER_AGENT,
        'Accept-Language': 'es-ES,es;q=0.9,en;q=0.8',
    }
    if skip_download:
        opts['skip_download'] = True
        return opts

    target = formato if formato in {'mp3', 'wav'} else 'mp3'
    opts['format'] = 'bestaudio/best'
    if target == 'mp3':
        opts['postprocessors'] = [{
            'key': 'FFmpegExtractAudio',
            'preferredcodec': 'mp3',
            'preferredquality': '320',
        }]
    else:
        opts['postprocessors'] = [{
            'key': 'FFmpegExtractAudio',
            'preferredcodec': 'wav',
        }]
        opts['postprocessor_args'] = {
            'extractaudio': ['-ar', '44100', '-ac', '2', '-c:a', 'pcm_s16le'],
        }
    return opts


def build_facebook_ydl_opts(formato=None, skip_download=False, **kwargs):
    """Configuración dedicada para Facebook (User-Agent de escritorio actualizado, sin args de YouTube)."""
    opts = _common_ydl_opts(**kwargs)
    opts['http_headers'] = {
        'User-Agent': DESKTOP_USER_AGENT,
        'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8',
        'Accept-Language': 'es-ES,es;q=0.9,en;q=0.8',
        'Sec-Fetch-Mode': 'navigate',
    }
    if skip_download:
        opts['skip_download'] = True
    elif formato:
        _apply_format_opts(opts, formato)
    return opts


def build_tiktok_ydl_opts(formato=None, skip_download=False, **kwargs):
    """Configuración dedicada para TikTok (sin args de YouTube)."""
    opts = _common_ydl_opts(**kwargs)
    opts['http_headers'] = {
        'User-Agent': DESKTOP_USER_AGENT,
        'Referer': 'https://www.tiktok.com/',
        'Accept-Language': 'es-ES,es;q=0.9,en;q=0.8',
    }
    if skip_download:
        opts['skip_download'] = True
    elif formato:
        _apply_format_opts(opts, formato)
    return opts


def build_instagram_ydl_opts(formato=None, skip_download=False, **kwargs):
    """Configuración dedicada para Instagram (sin args de YouTube)."""
    opts = _common_ydl_opts(**kwargs)
    opts['http_headers'] = {
        'User-Agent': DESKTOP_USER_AGENT,
        'Referer': 'https://www.instagram.com/',
        'Accept-Language': 'es-ES,es;q=0.9,en;q=0.8',
    }
    if skip_download:
        opts['skip_download'] = True
    elif formato:
        _apply_format_opts(opts, formato)
    return opts


def build_generic_ydl_opts(formato=None, skip_download=False, **kwargs):
    """Configuración limpia por defecto para cualquier otra plataforma compatible."""
    opts = _common_ydl_opts(**kwargs)
    opts['http_headers'] = {
        'User-Agent': DESKTOP_USER_AGENT,
    }
    if skip_download:
        opts['skip_download'] = True
    elif formato:
        _apply_format_opts(opts, formato)
    return opts


def build_platform_ydl_opts(platform, formato=None, profile=None, skip_download=False, **kwargs):
    if platform == 'youtube':
        return build_youtube_ydl_opts(formato=formato, profile=profile, skip_download=skip_download, **kwargs)
    if platform == 'soundcloud':
        return build_soundcloud_ydl_opts(formato=formato, skip_download=skip_download, **kwargs)
    if platform == 'facebook':
        return build_facebook_ydl_opts(formato=formato, skip_download=skip_download, **kwargs)
    if platform == 'tiktok':
        return build_tiktok_ydl_opts(formato=formato, skip_download=skip_download, **kwargs)
    if platform == 'instagram':
        return build_instagram_ydl_opts(formato=formato, skip_download=skip_download, **kwargs)
    return build_generic_ydl_opts(formato=formato, skip_download=skip_download, **kwargs)


# ===== RESPALDO AUTOMÁTICO TIKTOK (TIKWM API) =====
def _normalize_tikwm_url(value):
    raw = (value or '').strip()
    if not raw:
        return ''
    if raw.startswith('//'):
        return 'https:' + raw
    if raw.startswith('/'):
        return 'https://www.tikwm.com' + raw
    return raw


def _fetch_tikwm_data(url, timeout=20):
    """Consulta la API pública de TikWM para enlaces públicos de TikTok."""
    resp = requests.get(
        TIKWM_API_URL,
        params={'url': url, 'hd': 1},
        headers={
            'User-Agent': DESKTOP_USER_AGENT,
            'Accept': 'application/json, text/plain, */*',
            'Referer': 'https://www.tikwm.com/',
        },
        timeout=timeout,
    )
    resp.raise_for_status()
    payload = resp.json()
    if not isinstance(payload, dict) or payload.get('code') != 0:
        msg = payload.get('msg') if isinstance(payload, dict) else 'Respuesta inválida de TikWM'
        raise RuntimeError(f'TikWM respondió con error: {msg}')
    data = payload.get('data')
    if not isinstance(data, dict):
        raise RuntimeError('TikWM no devolvió datos del video.')
    return data


def _tikwm_info_payload(data, normalized_url):
    title = (data.get('title') or '').strip() or 'Video de TikTok'
    author = data.get('author') if isinstance(data.get('author'), dict) else {}
    uploader = (author.get('nickname') or author.get('unique_id') or '').strip()
    thumbnail = _normalize_tikwm_url(data.get('cover') or data.get('origin_cover') or '')
    duration = _format_duration(data.get('duration'))

    has_video = bool(_normalize_tikwm_url(data.get('hdplay') or data.get('play') or ''))
    music_info = data.get('music_info') if isinstance(data.get('music_info'), dict) else {}
    has_audio = bool(_normalize_tikwm_url(data.get('music') or music_info.get('play') or ''))
    audio_only = (not has_video) and has_audio
    formats = ['mp3', 'wav'] if audio_only else ['mp3', 'wav', 'mp4']

    return {
        'title': title,
        'uploader': uploader,
        'thumbnail': thumbnail,
        'duration': duration,
        'platform': 'tiktok',
        'audio_only': audio_only,
        'formats': formats,
        'normalized_url': normalized_url,
        'ready': True,
        'source': 'tikwm',
    }


def _safe_media_stem(title, media_id):
    clean_title = re.sub(r'[\\/:*?"<>|\r\n\t]+', ' ', (title or '').strip())
    clean_title = re.sub(r'\s+', ' ', clean_title).strip(' .')[:60]
    if not clean_title:
        clean_title = 'tiktok_video'
    clean_id = re.sub(r'[^A-Za-z0-9_-]+', '', str(media_id or ''))[:24]
    if clean_id:
        return f'{clean_title}_[{clean_id}]'
    return clean_title


def _download_stream_to_file(media_url, dest_path, uid, formato, timeout=60):
    """Descarga un archivo multimedia por streaming con actualización de progreso."""
    with requests.get(
        media_url,
        stream=True,
        timeout=timeout,
        headers={
            'User-Agent': DESKTOP_USER_AGENT,
            'Referer': 'https://www.tikwm.com/',
        },
    ) as resp:
        resp.raise_for_status()
        total = int(resp.headers.get('Content-Length') or 0)
        downloaded = 0
        started_at = time.time()
        last_update = 0.0

        with open(dest_path, 'wb') as fh:
            for chunk in resp.iter_content(chunk_size=65536):
                if not chunk:
                    continue
                fh.write(chunk)
                downloaded += len(chunk)
                now = time.time()
                if (now - last_update) >= 0.25:
                    last_update = now
                    elapsed = max(0.05, now - started_at)
                    speed_mb = (downloaded / elapsed) / (1024 * 1024)
                    if total > 0:
                        source_percent = min(100.0, (downloaded / total) * 100.0)
                        percent = 8.0 + (source_percent * 0.78)
                        status = f'Descargando · {source_percent:.0f}%'
                    else:
                        percent = 45.0
                        status = f'Descargando {formato.upper()}…'
                    _set_progress(progress_data, uid, {
                        'status': status,
                        'percent': round(percent, 1),
                        'stage': 'download',
                        'speed': f'{speed_mb:.1f} MB/s' if speed_mb > 0 else '',
                        'downloaded': _human_bytes(downloaded),
                        'total': _human_bytes(total),
                        'done': False,
                    })

    if not os.path.isfile(dest_path) or os.path.getsize(dest_path) <= 0:
        raise RuntimeError('La descarga desde TikWM quedó vacía.')


def _download_tiktok_via_tikwm(url, formato, job_dir, uid):
    """Descarga video MP4 sin marca de agua o audio MP3/WAV de TikTok vía TikWM."""
    _set_progress(progress_data, uid, {
        'status': 'Conectando con respaldo TikWM para TikTok…',
        'percent': 7,
        'stage': 'connect',
        'detail': 'yt-dlp fue bloqueado; usando respaldo público TikWM.',
        'retrying': True,
        'done': False,
    })

    data = _fetch_tikwm_data(url)
    stem = _safe_media_stem(data.get('title') or 'tiktok_video', data.get('id') or uid)
    music_info = data.get('music_info') if isinstance(data.get('music_info'), dict) else {}

    if formato == 'mp4':
        raw_candidates = [
            _normalize_tikwm_url(data.get('hdplay')),
            _normalize_tikwm_url(data.get('play')),
        ]
    else:
        raw_candidates = [
            _normalize_tikwm_url(data.get('music')),
            _normalize_tikwm_url(music_info.get('play')),
            _normalize_tikwm_url(data.get('play')),
            _normalize_tikwm_url(data.get('hdplay')),
        ]

    candidates = []
    for item in raw_candidates:
        if item and item not in candidates:
            candidates.append(item)

    if not candidates:
        raise RuntimeError('TikWM no devolvió enlaces de descarga válidos para este TikTok.')

    if formato == 'mp4':
        output_path = os.path.join(job_dir, f'{stem}.mp4')
        last_err = None
        for media_url in candidates:
            try:
                _download_stream_to_file(media_url, output_path, uid, formato)
                return output_path
            except Exception as err:
                last_err = err
                _remove_path_safe(output_path)
        raise last_err or RuntimeError('No se pudo descargar el video MP4 desde TikWM.')

    # Audio (MP3 / WAV): descarga fuente y convierte con FFmpeg
    src_path = os.path.join(job_dir, f'{stem}_tikwm_src.tmp')
    output_path = os.path.join(job_dir, f'{stem}.{formato}')
    last_err = None
    downloaded_ok = False
    for media_url in candidates:
        try:
            _download_stream_to_file(media_url, src_path, uid, formato)
            downloaded_ok = True
            break
        except Exception as err:
            last_err = err
            _remove_path_safe(src_path)

    if not downloaded_ok:
        raise last_err or RuntimeError('No se pudo descargar el audio desde TikWM.')

    _set_progress(progress_data, uid, {
        'status': f'Convirtiendo audio a {formato.upper()} con FFmpeg…',
        'percent': 92,
        'stage': 'process',
        'detail': 'Aplicando códecs de salida.',
        'speed': '',
        'done': False,
    })

    if formato == 'mp3':
        cmd = [
            'ffmpeg', '-hide_banner', '-loglevel', 'error', '-i', src_path,
            '-vn', '-ar', '44100', '-ac', '2', '-c:a', 'libmp3lame', '-b:a', '320k',
            '-y', output_path,
        ]
    else:
        cmd = [
            'ffmpeg', '-hide_banner', '-loglevel', 'error', '-i', src_path,
            '-vn', '-ar', '44100', '-ac', '2', '-c:a', 'pcm_s16le',
            '-y', output_path,
        ]

    result = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
    _remove_path_safe(src_path)

    if result.returncode != 0 or not os.path.isfile(output_path) or os.path.getsize(output_path) <= 0:
        err_tail = (result.stderr or '').strip()[-300:]
        raise RuntimeError(f'FFmpeg no pudo convertir el audio de TikTok: {err_tail}')

    return output_path


# ===== MANEJO DE ERRORES DESCRIPTIVO =====
def _is_youtube_retryable(exc):
    lowered = str(exc).lower()
    return any(token in lowered for token in (
        'http error 403',
        '403: forbidden',
        'forbidden',
        'http error 429',
        'too many requests',
        'confirm you’re not a bot',
        'confirm you\'re not a bot',
        'not a bot',
        'sign in to confirm',
        'po token',
        'requested format is not available',
    ))


def _classify_download_error(exc, platform='generic'):
    message = str(exc)
    lowered = message.lower()

    if any(k in lowered for k in ('private video', 'this video is private', 'private track', 'private')):
        return (
            'private_video',
            'Este contenido es privado y no puede descargarse públicamente.',
        )

    if any(k in lowered for k in (
        'confirm you’re not a bot',
        'confirm you\'re not a bot',
        'not a bot',
        'sign in to confirm',
        'http error 429',
        'too many requests',
    )):
        if platform == 'youtube' and not get_youtube_cookies_path():
            return (
                'bot_blocked',
                'YouTube bloqueó la IP del servidor por verificación anti-bot. '
                'Configura YOUTUBE_COOKIES_B64 en Render o inténtalo más tarde.',
            )
        return (
            'bot_blocked',
            'La plataforma aplicó una verificación anti-bot temporal a esta solicitud. '
            'Actualiza tus cookies o inténtalo de nuevo en unos minutos.',
        )

    if 'http error 403' in lowered or '403: forbidden' in lowered or 'forbidden' in lowered:
        if platform == 'youtube':
            if not JS_RUNTIMES:
                return (
                    'runtime_missing',
                    'YouTube rechazó la descarga (403) porque falta un runtime JS (Node.js 20+ o Deno 2+) en el servidor.',
                )
            if not get_youtube_cookies_path():
                return (
                    'bot_blocked',
                    'YouTube rechazó temporalmente la descarga (403) desde la IP del servidor. '
                    'Añadir YOUTUBE_COOKIES_B64 en Render suele resolver este bloqueo.',
                )
        return (
            'bot_blocked',
            'El servidor de origen rechazó el acceso al flujo multimedia (403). Intenta nuevamente en unos minutos.',
        )

    if any(k in lowered for k in ('age-restricted', 'confirm your age', 'login required', 'log in', 'cookies', 'members-only')):
        return (
            'auth_required',
            'Este contenido requiere iniciar sesión o verificación de edad y no es accesible públicamente.',
        )

    if any(k in lowered for k in (
        'video unavailable',
        'this video has been removed',
        'not available in your country',
        'geo-restricted',
        'copyright',
        'has been terminated',
        'track is not available',
    )):
        return (
            'unavailable',
            'El contenido fue eliminado, no está disponible o tiene restricción geográfica.',
        )

    if any(k in lowered for k in (
        'unsupported url',
        'is not a valid url',
        'unable to extract',
        'no video formats found',
        'no media found',
        'cannot parse data',
    )):
        return (
            'invalid_url',
            'Enlace inválido o no compatible. Verifica que sea una publicación, video o pista directa y pública.',
        )

    if 'timed out' in lowered or 'timeout' in lowered:
        return (
            'timeout',
            'La plataforma tardó demasiado en responder. Vuelve a intentarlo en unos segundos.',
        )

    return (
        'download_failed',
        'No se pudo procesar el enlace. Verifica que sea público y vuelve a intentarlo.',
    )


# ===== UTILIDADES FFPROBE / FFMPEG =====
def _probe_media_info(path):
    """Inspecciona streams y duración con ffprobe, ignorando carátulas embebidas como pistas de video."""
    info = {'has_audio': False, 'has_video': False, 'duration': None}
    try:
        result = subprocess.run(
            [
                'ffprobe', '-v', 'error',
                '-show_entries', 'format=duration:stream=codec_type,codec_name:stream_disposition=attached_pic',
                '-of', 'json',
                path,
            ],
            capture_output=True, text=True, timeout=20,
        )
        if result.returncode != 0:
            return info
        payload = json.loads(result.stdout or '{}')
        dur = payload.get('format', {}).get('duration')
        if dur is not None:
            try:
                val = float(dur)
                if val > 0:
                    info['duration'] = val
            except (TypeError, ValueError):
                pass

        image_codecs = {'mjpeg', 'png', 'bmp', 'gif', 'webp', 'tiff'}
        for stream in payload.get('streams', []):
            ctype = (stream.get('codec_type') or '').lower()
            cname = (stream.get('codec_name') or '').lower()
            attached = int(stream.get('disposition', {}).get('attached_pic', 0) or 0)
            if ctype == 'audio':
                info['has_audio'] = True
            elif ctype == 'video' and attached == 0 and cname not in image_codecs:
                info['has_video'] = True
    except Exception:
        pass
    return info


def _run_ffmpeg_with_progress(cmd, duration, uid, label):
    process = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        bufsize=1,
        universal_newlines=True,
    )
    current_percent = 14.0
    current_speed = ''
    stderr_text = ''

    _set_progress(convert_progress, uid, {
        'status': label,
        'percent': current_percent,
        'stage': 'process',
        'detail': 'FFmpeg inició el procesamiento.',
        'done': False,
    })

    if process.stdout:
        for raw_line in process.stdout:
            line = raw_line.strip()
            if '=' not in line:
                continue
            key, value = line.split('=', 1)

            if key == 'speed' and value and value != 'N/A':
                current_speed = value
            elif key in {'out_time_us', 'out_time_ms'} and duration:
                try:
                    elapsed = float(value) / 1_000_000
                    current_percent = min(96.0, 14.0 + (elapsed / duration) * 82.0)
                except (TypeError, ValueError, ZeroDivisionError):
                    pass
            elif key == 'progress':
                if value == 'continue' and not duration:
                    current_percent = min(94.0, current_percent + 3.5)
                elif value == 'end':
                    current_percent = 98.0

            if uid and key in {'out_time_us', 'out_time_ms', 'progress', 'speed'}:
                _set_progress(convert_progress, uid, {
                    'status': label,
                    'percent': round(current_percent, 1),
                    'stage': 'process',
                    'speed': current_speed,
                    'detail': f'Procesando con FFmpeg{f" · {current_speed}" if current_speed else ""}.',
                    'done': False,
                })

    if process.stderr:
        stderr_text = process.stderr.read() or ''
    return_code = process.wait()
    return return_code, stderr_text


def _reset_job_dir(job_dir):
    _remove_path_safe(job_dir)
    os.makedirs(job_dir, exist_ok=True)


def _find_download_result(job_dir, formato):
    wanted = {
        'mp3': {'.mp3'},
        'wav': {'.wav'},
        'mp4': {'.mp4', '.m4v'},
    }.get(formato, set())
    ignored = {'.part', '.ytdl', '.jpg', '.jpeg', '.png', '.webp', '.json', '.description'}
    files = []
    for root, _, names in os.walk(job_dir):
        for name in names:
            path = os.path.join(root, name)
            suffix = Path(name).suffix.lower()
            if suffix in ignored or name.endswith('.part'):
                continue
            try:
                size = os.path.getsize(path)
            except OSError:
                continue
            if wanted and suffix in wanted:
                files.append((2, size, path))
            elif suffix in {'.mp3', '.wav', '.mp4', '.m4a', '.webm', '.mkv', '.opus', '.ogg', '.flac'}:
                files.append((1, size, path))
    if not files:
        return None
    files.sort(reverse=True)
    return files[0][2]


def _pick_thumbnail(info):
    thumb = info.get('thumbnail')
    if thumb:
        return thumb
    thumbs = info.get('thumbnails') or []
    for item in reversed(thumbs):
        if item.get('url'):
            return item['url']
    return ''


def _is_audio_only_metadata(info, platform):
    if platform == 'soundcloud':
        return True
    vcodec = (info.get('vcodec') or '').lower()
    if vcodec == 'none':
        return True
    formats = info.get('formats') or []
    if formats:
        has_video = any(
            (f.get('vcodec') or 'none').lower() != 'none'
            for f in formats
        )
        if not has_video:
            return True
    return False


# ===== RUTAS DE PÁGINAS Y HEALTH =====
@app.route('/health')
def health():
    return jsonify({
        'ok': True,
        'ffmpeg': bool(shutil.which('ffmpeg')),
        'ffprobe': bool(shutil.which('ffprobe')),
        'js_runtime': next(iter(JS_RUNTIMES), None),
        'pot_server': _pot_server_available(),
        'youtube_cookies': bool(get_youtube_cookies_path()),
    })


@app.route('/')
def index():
    return render_template('index.html')


@app.route('/terminos')
def terminos():
    return render_template('terminos.html')


@app.route('/privacidad')
def privacidad():
    return render_template('privacidad.html')


@app.route('/status/<uid>')
def download_status(uid):
    return jsonify(_get_progress(
        progress_data,
        uid,
        {'status': 'Conectando…', 'percent': 0, 'stage': 'connect', 'done': False},
    ))


@app.route('/convert-status/<uid>')
def convert_status(uid):
    return jsonify(_get_progress(
        convert_progress,
        uid,
        {'status': 'Preparando…', 'percent': 0, 'stage': 'prepare', 'done': False},
    ))


# ===== METADATA DE URL =====
@app.route('/info', methods=['POST'])
def obtener_info():
    payload = request.get_json(silent=True) or {}
    raw_url = (payload.get('url') or '').strip()
    if not is_valid_public_url(raw_url):
        return jsonify({
            'error': 'Ingresa una URL http o https válida.',
            'error_code': 'invalid_url',
        }), 400

    platform = detect_platform(raw_url)
    url = normalize_platform_url(raw_url, platform)

    try:
        info = None
        last_exc = None

        if platform == 'youtube':
            attempts = _youtube_attempts(skip_download=True)
            for profile in attempts:
                try:
                    ydl_opts = build_youtube_ydl_opts(profile=profile, skip_download=True)
                    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                        info = ydl.extract_info(url, download=False)
                    last_exc = None
                    break
                except Exception as exc:
                    last_exc = exc
                    if not _is_youtube_retryable(exc):
                        break
        elif platform == 'tiktok':
            try:
                ydl_opts = build_platform_ydl_opts(platform, skip_download=True)
                with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                    info = ydl.extract_info(url, download=False)
            except Exception as yt_exc:
                app.logger.warning('yt-dlp falló en /info para TikTok; usando respaldo TikWM: %s', yt_exc)
                try:
                    tikwm_data = _fetch_tikwm_data(url)
                    return jsonify(_tikwm_info_payload(tikwm_data, url))
                except Exception as tikwm_exc:
                    app.logger.warning('Respaldo TikWM también falló en /info: %s', tikwm_exc)
                    raise yt_exc
        else:
            ydl_opts = build_platform_ydl_opts(platform, skip_download=True)
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                info = ydl.extract_info(url, download=False)

        if last_exc is not None or info is None:
            raise last_exc or RuntimeError('No se pudo obtener metadata.')

        # Si el extractor devolvió una lista/entrada única, tomamos el primer elemento válido.
        if info.get('_type') == 'playlist' and info.get('entries'):
            entries = [e for e in info['entries'] if e]
            if entries:
                info = entries[0]

        audio_only = _is_audio_only_metadata(info, platform)
        available_formats = ['mp3', 'wav'] if audio_only else ['mp3', 'wav', 'mp4']

        return jsonify({
            'title': info.get('title') or 'Contenido multimedia',
            'uploader': info.get('uploader') or info.get('channel') or info.get('artist') or '',
            'thumbnail': _pick_thumbnail(info),
            'duration': _format_duration(info.get('duration')),
            'platform': platform if platform != 'generic' else (info.get('extractor_key') or 'web').lower(),
            'audio_only': audio_only,
            'formats': available_formats,
            'normalized_url': url,
        })
    except Exception as exc:
        app.logger.warning('No se pudo obtener metadata (%s): %s', platform, exc)
        error_code, user_message = _classify_download_error(exc, platform)
        return jsonify({'error': user_message, 'error_code': error_code}), 422


# ===== DESCARGA DESDE URL =====
@app.route('/descargar', methods=['POST'])
def descargar():
    raw_url = (request.form.get('url') or '').strip()
    formato = (request.form.get('formato') or '').lower().strip()
    uid = secure_filename(request.form.get('uid') or uuid.uuid4().hex[:14]) or uuid.uuid4().hex[:14]

    if not is_valid_public_url(raw_url):
        _set_progress(progress_data, uid, {'error': 'URL inválida.', 'error_code': 'invalid_url', 'done': True})
        return jsonify({'error': 'URL inválida.', 'error_code': 'invalid_url'}), 400
    if formato not in {'mp3', 'wav', 'mp4'}:
        _set_progress(progress_data, uid, {'error': 'Formato no soportado.', 'done': True})
        return jsonify({'error': 'Formato no soportado.'}), 400

    platform = detect_platform(raw_url)
    if platform == 'soundcloud' and formato == 'mp4':
        msg = 'SoundCloud solo ofrece pistas de audio. Selecciona MP3 o WAV.'
        _set_progress(progress_data, uid, {'error': msg, 'done': True})
        return jsonify({'error': msg, 'error_code': 'audio_only_platform'}), 400

    url = normalize_platform_url(raw_url, platform)

    _set_progress(progress_data, uid, {
        'status': 'Resolviendo la fuente…',
        'percent': 4,
        'stage': 'connect',
        'detail': f'Preparando salida {formato.upper()}.',
        'done': False,
    })

    job_dir = os.path.join(DOWNLOAD_FOLDER, f'job_{uid}_{uuid.uuid4().hex[:6]}')
    _reset_job_dir(job_dir)

    def my_hook(d):
        if d['status'] == 'downloading':
            total = d.get('total_bytes') or d.get('total_bytes_estimate') or 0
            downloaded = d.get('downloaded_bytes') or 0
            if total > 0:
                source_percent = (downloaded / total) * 100
                percent = 8 + (source_percent * 0.78)
            else:
                source_percent = 0
                percent = 40

            speed = d.get('speed') or 0
            speed_mb = speed / (1024 * 1024)
            _set_progress(progress_data, uid, {
                'status': f'Descargando {formato.upper()}…' if source_percent <= 0 else f'Descargando · {source_percent:.0f}%',
                'percent': round(percent, 1),
                'stage': 'download',
                'speed': f'{speed_mb:.1f} MB/s' if speed_mb > 0 else '',
                'downloaded': _human_bytes(downloaded),
                'total': _human_bytes(total),
                'eta': _eta_text(d.get('eta')) if d.get('eta') is not None else '',
                'done': False,
            })
        elif d['status'] == 'finished':
            _set_progress(progress_data, uid, {
                'status': 'Transferencia completada. Procesando…',
                'percent': 88,
                'stage': 'process',
                'detail': 'Preparando el archivo final con FFmpeg.',
                'speed': '',
                'done': False,
            })

    def my_pp_hook(d):
        if d['status'] == 'started':
            label = 'Extrayendo audio con FFmpeg…' if formato in {'mp3', 'wav'} else 'Empaquetando video MP4…'
            _set_progress(progress_data, uid, {
                'status': label,
                'percent': 93,
                'stage': 'process',
                'detail': 'Aplicando códecs de salida.',
                'speed': '',
                'done': False,
            })
        elif d['status'] == 'finished':
            _set_progress(progress_data, uid, {
                'status': 'Finalizando archivo…',
                'percent': 97,
                'stage': 'process',
                'detail': 'Enviando descarga al navegador.',
                'speed': '',
                'done': False,
            })

    try:
        last_exc = None
        used_profile = platform

        if platform == 'youtube':
            attempts = _youtube_attempts(formato=formato, skip_download=False)
            for idx, profile in enumerate(attempts):
                used_profile = profile['name']
                if idx > 0:
                    _reset_job_dir(job_dir)
                    _set_progress(progress_data, uid, {
                        'status': profile['label'],
                        'percent': 6 + min(idx, 3) * 2,
                        'stage': 'connect',
                        'detail': profile['detail'],
                        'retrying': True,
                        'done': False,
                    })
                try:
                    ydl_opts = build_youtube_ydl_opts(
                        formato=formato,
                        profile=profile,
                        job_dir=job_dir,
                        progress_hooks=[my_hook],
                        postprocessor_hooks=[my_pp_hook],
                    )
                    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                        ydl.extract_info(url, download=True)
                    last_exc = None
                    break
                except Exception as exc:
                    last_exc = exc
                    if not _is_youtube_retryable(exc):
                        raise
                    app.logger.warning('YouTube falló con perfil %s: %s', used_profile, exc)
                    continue
        elif platform == 'tiktok':
            try:
                ydl_opts = build_platform_ydl_opts(
                    platform,
                    formato=formato,
                    job_dir=job_dir,
                    progress_hooks=[my_hook],
                    postprocessor_hooks=[my_pp_hook],
                )
                with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                    ydl.extract_info(url, download=True)
            except Exception as yt_exc:
                app.logger.warning('yt-dlp falló en /descargar para TikTok; usando respaldo TikWM: %s', yt_exc)
                _reset_job_dir(job_dir)
                used_profile = 'tiktok-tikwm'
                try:
                    _download_tiktok_via_tikwm(url, formato, job_dir, uid)
                except Exception as tikwm_exc:
                    app.logger.warning('Respaldo TikWM también falló en /descargar: %s', tikwm_exc)
                    raise yt_exc
        else:
            ydl_opts = build_platform_ydl_opts(
                platform,
                formato=formato,
                job_dir=job_dir,
                progress_hooks=[my_hook],
                postprocessor_hooks=[my_pp_hook],
            )
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                ydl.extract_info(url, download=True)

        if last_exc is not None:
            raise last_exc

        filename = _find_download_result(job_dir, formato)
        if not filename or not os.path.isfile(filename):
            raise FileNotFoundError('No se encontró el archivo resultante tras la descarga.')

        _set_progress(progress_data, uid, {
            'status': 'Archivo listo.',
            'percent': 100,
            'stage': 'process',
            'detail': 'Descarga completada.',
            'profile': used_profile,
            'done': True,
        })

        return _send_file_and_cleanup(filename, os.path.basename(filename), job_dir)

    except Exception as exc:
        app.logger.exception('Error durante la descarga (%s)', platform)
        error_code, user_message = _classify_download_error(exc, platform)
        _set_progress(progress_data, uid, {
            'error': user_message,
            'error_code': error_code,
            'status': user_message,
            'percent': 0,
            'stage': 'error',
            'done': True,
        })
        _remove_path_safe(job_dir)
        return jsonify({'error': user_message, 'error_code': error_code}), 422


# ===== CONVERTIDOR LOCAL INTELIGENTE (VIDEO / AUDIO / AUDIO -> MP4) =====
def _build_conversion_command(input_path, output_path, target_format, is_video_source, cover_path=None):
    if target_format == 'mp3':
        return (
            [
                'ffmpeg', '-hide_banner', '-loglevel', 'error', '-i', input_path,
                '-vn', '-ar', '44100', '-ac', '2', '-c:a', 'libmp3lame', '-b:a', '320k',
                '-progress', 'pipe:1', '-nostats', '-y', output_path,
            ],
            'Convirtiendo a MP3 (320 kbps)…',
        )

    if target_format == 'wav':
        return (
            [
                'ffmpeg', '-hide_banner', '-loglevel', 'error', '-i', input_path,
                '-vn', '-ar', '44100', '-ac', '2', '-c:a', 'pcm_s16le',
                '-progress', 'pipe:1', '-nostats', '-y', output_path,
            ],
            'Convirtiendo a WAV (16-bit / 44.1 kHz)…',
        )

    if target_format == 'flac':
        return (
            [
                'ffmpeg', '-hide_banner', '-loglevel', 'error', '-i', input_path,
                '-vn', '-c:a', 'flac', '-compression_level', '5',
                '-progress', 'pipe:1', '-nostats', '-y', output_path,
            ],
            'Convirtiendo a FLAC sin pérdida…',
        )

    if target_format == 'm4a':
        return (
            [
                'ffmpeg', '-hide_banner', '-loglevel', 'error', '-i', input_path,
                '-vn', '-c:a', 'aac', '-b:a', '256k', '-movflags', '+faststart',
                '-progress', 'pipe:1', '-nostats', '-y', output_path,
            ],
            'Convirtiendo a M4A (AAC)…',
        )

    # Target MP4
    if is_video_source:
        return (
            [
                'ffmpeg', '-hide_banner', '-loglevel', 'error', '-i', input_path,
                '-c:v', 'libx264', '-preset', 'fast', '-crf', '23', '-pix_fmt', 'yuv420p',
                '-c:a', 'aac', '-b:a', '192k', '-movflags', '+faststart',
                '-progress', 'pipe:1', '-nostats', '-y', output_path,
            ],
            'Re-encodeando video a MP4 (H.264/AAC)…',
        )

    # Audio -> MP4 (con portada opcional o fondo oscuro minimalista 1280x720)
    if cover_path:
        vf = (
            'scale=1280:720:force_original_aspect_ratio=decrease,'
            'pad=1280:720:(ow-iw)/2:(oh-ih)/2:color=#081014,format=yuv420p'
        )
        return (
            [
                'ffmpeg', '-hide_banner', '-loglevel', 'error',
                '-loop', '1', '-framerate', '2', '-i', cover_path,
                '-i', input_path,
                '-vf', vf,
                '-c:v', 'libx264', '-tune', 'stillimage', '-preset', 'ultrafast', '-crf', '24',
                '-c:a', 'aac', '-b:a', '320k',
                '-movflags', '+faststart', '-shortest',
                '-progress', 'pipe:1', '-nostats', '-y', output_path,
            ],
            'Generando video MP4 con portada…',
        )

    return (
        [
            'ffmpeg', '-hide_banner', '-loglevel', 'error',
            '-f', 'lavfi', '-i', 'color=c=#081014:s=1280x720:r=24',
            '-i', input_path,
            '-pix_fmt', 'yuv420p',
            '-c:v', 'libx264', '-tune', 'stillimage', '-preset', 'ultrafast', '-crf', '24',
            '-c:a', 'aac', '-b:a', '320k',
            '-movflags', '+faststart', '-shortest',
            '-progress', 'pipe:1', '-nostats', '-y', output_path,
        ],
        'Generando video MP4 desde audio…',
    )


def _handle_conversion(forced_target=None):
    if 'archivo' not in request.files:
        return jsonify({'error': 'No se recibió ningún archivo.'}), 400

    archivo = request.files['archivo']
    if not archivo or not archivo.filename:
        return jsonify({'error': 'Selecciona un archivo válido.'}), 400

    uid = secure_filename(request.form.get('uid') or uuid.uuid4().hex[:14]) or uuid.uuid4().hex[:14]
    target = (forced_target or request.form.get('formato') or '').lower().strip()
    if target not in ALLOWED_CONVERT_TARGETS:
        return jsonify({'error': 'Formato de salida no soportado. Usa MP3, WAV, FLAC, M4A o MP4.'}), 400

    ext = archivo.filename.rsplit('.', 1)[-1].lower() if '.' in archivo.filename else ''
    if ext not in VIDEO_EXTENSIONS and ext not in AUDIO_EXTENSIONS:
        return jsonify({
            'error': f'Extensión .{ext or "desconocida"} no soportada. Usa archivos de audio o video estándar.',
        }), 400

    job_dir = os.path.join(CONVERT_FOLDER, f'job_{uid}_{uuid.uuid4().hex[:6]}')
    os.makedirs(job_dir, exist_ok=True)

    try:
        nombre_base = secure_filename(archivo.filename.rsplit('.', 1)[0]) or 'archivo'
        input_path = os.path.join(job_dir, f'input.{ext}')
        output_path = os.path.join(job_dir, f'{nombre_base}.{target}')
        archivo.save(input_path)

        cover_path = None
        portada = request.files.get('portada')
        if portada and portada.filename:
            cover_ext = portada.filename.rsplit('.', 1)[-1].lower() if '.' in portada.filename else ''
            if cover_ext not in IMAGE_EXTENSIONS:
                _remove_path_safe(job_dir)
                return jsonify({'error': 'La portada debe ser una imagen JPG, PNG o WEBP.'}), 400
            cover_path = os.path.join(job_dir, f'cover.{cover_ext}')
            portada.save(cover_path)

        media = _probe_media_info(input_path)
        is_video_source = media['has_video'] and (ext in VIDEO_EXTENSIONS or ext not in AUDIO_EXTENSIONS)

        if target in {'mp3', 'wav', 'flac', 'm4a'} and not media['has_audio']:
            _remove_path_safe(job_dir)
            return jsonify({'error': 'El archivo no contiene una pista de audio válida para extraer.'}), 400

        if target == 'mp4' and not is_video_source and not media['has_audio']:
            _remove_path_safe(job_dir)
            return jsonify({'error': 'El archivo no contiene pistas válidas de audio ni video.'}), 400

        _set_progress(convert_progress, uid, {
            'status': 'Archivo analizado. Iniciando FFmpeg…',
            'percent': 12,
            'stage': 'prepare',
            'detail': 'Preparando parámetros de codificación.',
            'done': False,
        })

        cmd, label = _build_conversion_command(
            input_path=input_path,
            output_path=output_path,
            target_format=target,
            is_video_source=is_video_source,
            cover_path=cover_path,
        )

        return_code, ffmpeg_error = _run_ffmpeg_with_progress(cmd, media['duration'], uid, label)

        # Limpiamos inmediatamente los archivos de entrada para ahorrar disco en Render.
        _remove_path_safe(input_path)
        if cover_path:
            _remove_path_safe(cover_path)

        if return_code != 0 or not os.path.isfile(output_path):
            app.logger.warning('FFmpeg falló (code=%s): %s', return_code, ffmpeg_error[-400:])
            msg = 'FFmpeg no pudo convertir este archivo. Comprueba que no esté dañado.'
            _set_progress(convert_progress, uid, {'error': msg, 'done': True})
            _remove_path_safe(job_dir)
            return jsonify({'error': msg}), 500

        _set_progress(convert_progress, uid, {
            'status': f'{target.upper()} listo.',
            'percent': 100,
            'stage': 'done',
            'detail': 'Conversión completada.',
            'done': True,
        })

        return _send_file_and_cleanup(output_path, f'{nombre_base}.{target}', job_dir)

    except subprocess.TimeoutExpired:
        msg = 'La conversión excedió el tiempo límite. Prueba con un archivo más pequeño.'
        _set_progress(convert_progress, uid, {'error': msg, 'done': True})
        _remove_path_safe(job_dir)
        return jsonify({'error': msg}), 500
    except Exception as exc:
        app.logger.exception('Error en conversión local')
        traceback.print_exc()
        msg = 'Ocurrió un error inesperado durante la conversión.'
        _set_progress(convert_progress, uid, {'error': msg, 'done': True})
        _remove_path_safe(job_dir)
        return jsonify({'error': msg}), 500


@app.route('/convertir', methods=['POST'])
def convertir():
    return _handle_conversion()


@app.route('/convertir-audio', methods=['POST'])
def convertir_audio():
    return _handle_conversion(forced_target=request.form.get('formato') or 'mp3')


@app.route('/convertir-video', methods=['POST'])
def convertir_video():
    return _handle_conversion(forced_target=request.form.get('formato') or 'mp4')


if __name__ == '__main__':
    if JS_RUNTIMES:
        print('LushiTube · runtime JS detectado:', ', '.join(JS_RUNTIMES.keys()))
    else:
        print('LushiTube · AVISO: no se detectó Node.js 20+ ni Deno 2+. YouTube puede devolver 403.')
    app.run(
        host='0.0.0.0',
        port=int(os.environ.get('PORT', '5000')),
        debug=os.environ.get('FLASK_DEBUG') == '1',
    )
