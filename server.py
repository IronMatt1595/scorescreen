#!/usr/bin/env python3
"""
Score Screen helper — runs on the Raspberry Pi.

  * Serves the app (index.html) to the screen's browser at http://localhost:8080
  * Passes score requests through to ESPN (/espn/, /espn2/ and /espncore/), which also
    gets around the browser blocking some ESPN lists
  * Lets the app manage Wi-Fi through NetworkManager's `nmcli` tool:
        GET  /api/wifi/status    current network, signal, internet yes/no
        GET  /api/wifi/scan      nearby networks
        GET  /api/wifi/saved     networks the screen remembers
        POST /api/wifi/connect   {"ssid": "...", "password": "...", "hidden": false}
        POST /api/wifi/forget    {"ssid": "..."}
    Wi-Fi requests are only accepted from the screen itself (localhost).

Python 3 standard library only — nothing to install.
"""
import glob
import json
import re
import os
import subprocess
import shutil
import socket
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
APP_FILE = os.path.join(HERE, 'index.html')
PORT = int(os.environ.get('SCORE_PORT', '8080'))
NMCLI = os.environ.get('NMCLI', 'nmcli')
ESPN = {
    '/espn/': 'https://site.api.espn.com/apis/site/v2/sports/',
    '/espn2/': 'https://site.api.espn.com/apis/v2/sports/',
    '/espncore/': 'https://sports.core.api.espn.com/v2/sports/',
}
# Tells the app it is running on the device: use this server for scores and Wi-Fi.
DEVICE_SNIPPET = (b"<script>window.SCORE_PROXY='/espn/';window.SCORE_PROXY_V2='/espn2/';"
                  b"window.SCORE_PROXY_CORE='/espncore/';window.SCORE_DEVICE=true;</script>")


def nmcli(args, timeout=30):
    """Run nmcli with a list of arguments (never through a shell). Returns (ok, output)."""
    try:
        p = subprocess.run([NMCLI, *args], capture_output=True, text=True, timeout=timeout)
        out = (p.stdout or '') + (p.stderr or '')
        return p.returncode == 0, out.strip()
    except FileNotFoundError:
        return False, 'NetworkManager (nmcli) is not available on this device.'
    except subprocess.TimeoutExpired:
        return False, 'Timed out talking to the network manager.'


def split_terse(line):
    """nmcli -t output separates fields with ':' and escapes literal ':' and '\\' with a backslash."""
    fields, cur, esc = [], [], False
    for ch in line:
        if esc:
            cur.append(ch)
            esc = False
        elif ch == '\\':
            esc = True
        elif ch == ':':
            fields.append(''.join(cur))
            cur = []
        else:
            cur.append(ch)
    fields.append(''.join(cur))
    return fields


def wifi_status():
    ok, out = nmcli(['-t', '-f', 'ACTIVE,SSID,SIGNAL,SECURITY', 'device', 'wifi', 'list', '--rescan', 'no'])
    current = None
    if ok:
        for line in out.splitlines():
            f = split_terse(line)
            if len(f) >= 4 and f[0] == 'yes':
                current = {'ssid': f[1], 'signal': int(f[2] or 0), 'secure': bool(f[3] and f[3] != '--')}
                break
    ok2, conn = nmcli(['-t', '-f', 'CONNECTIVITY', 'general'])
    return {
        'available': ok,
        'connected': current is not None,
        'network': current,
        'internet': ok2 and conn.strip() == 'full',
        'error': None if ok else out,
    }


def wifi_scan():
    ok, out = nmcli(['-t', '-f', 'IN-USE,SSID,SIGNAL,SECURITY', 'device', 'wifi', 'list', '--rescan', 'yes'], timeout=40)
    if not ok:
        return {'ok': False, 'error': out, 'networks': []}
    best = {}
    for line in out.splitlines():
        f = split_terse(line)
        if len(f) < 4 or not f[1]:
            continue                      # hidden networks have no name
        ssid, signal = f[1], int(f[2] or 0)
        net = {'ssid': ssid, 'signal': signal, 'secure': bool(f[3] and f[3] != '--'), 'inUse': f[0].strip() == '*'}
        if ssid not in best or signal > best[ssid]['signal'] or net['inUse']:
            net['inUse'] = net['inUse'] or best.get(ssid, {}).get('inUse', False)
            best[ssid] = net
    saved = {n['ssid'] for n in wifi_saved()['networks']}
    nets = sorted(best.values(), key=lambda n: (not n['inUse'], -n['signal']))
    for n in nets:
        n['saved'] = n['ssid'] in saved
    return {'ok': True, 'networks': nets}


def wifi_saved():
    ok, out = nmcli(['-t', '-f', 'NAME,TYPE', 'connection', 'show'])
    nets = []
    if ok:
        for line in out.splitlines():
            f = split_terse(line)
            if len(f) >= 2 and f[1] in ('802-11-wireless', 'wifi'):
                nets.append({'ssid': f[0]})
    return {'ok': ok, 'networks': nets}


def friendly(msg):
    m = msg.lower()
    if 'secrets were required' in m or 'no secrets' in m or 'password' in m and 'invalid' in m:
        return 'That password didn’t work. Check it and try again.'
    if 'no network with ssid' in m:
        return 'Couldn’t find that network. Move closer to the router or check the name.'
    if 'timed out' in m or 'timeout' in m:
        return 'The network didn’t answer in time. Try again.'
    return 'Couldn’t connect: ' + msg.splitlines()[-1][:160] if msg else 'Couldn’t connect.'


def wifi_connect(ssid, password, hidden=False):
    if not ssid or len(ssid) > 64:
        return {'ok': False, 'error': 'Please choose a network.'}
    if password and not (8 <= len(password) <= 63):
        return {'ok': False, 'error': 'Wi-Fi passwords are 8 to 63 characters long.'}
    args = ['--wait', '40', 'device', 'wifi', 'connect', ssid]
    if password:
        args += ['password', password]
    if hidden:
        args += ['hidden', 'yes']
    ok, out = nmcli(args, timeout=50)
    if not ok and password:
        # A stale saved profile with an old password can block the new one: remove it and try once more.
        nmcli(['connection', 'delete', 'id', ssid])
        ok, out = nmcli(args, timeout=50)
    if ok:
        threading.Thread(target=powersave_off, daemon=True).start()
    return {'ok': True} if ok else {'ok': False, 'error': friendly(out)}


# ======================= Wi-Fi watchdog =======================
# The Pi's Wi-Fi chip can fall asleep and never wake: it still shows as connected, but nothing gets through.
# Every minute, check that the internet can really be reached; after 3 failed minutes, reconnect the Wi-Fi
# (then, if that didn't help, switch the radio off and on), at most once every 5 minutes.
def log(msg):
    print(time.strftime('%Y-%m-%d %H:%M:%S ') + msg, file=sys.stderr, flush=True)


def nm(args, timeout=30):
    """nmcli as this user; if NetworkManager says no, again through sudo (no password on Raspberry Pi OS)."""
    ok, out = nmcli(args, timeout)
    if not ok and re.search(r'not authori|insufficient privileges|permission', out, re.I):
        try:
            p = subprocess.run(['sudo', '-n', NMCLI, *args], capture_output=True, text=True, timeout=timeout)
            ok, out = p.returncode == 0, ((p.stdout or '') + (p.stderr or '')).strip()
        except (OSError, subprocess.TimeoutExpired) as e:
            ok, out = False, str(e)
    return ok, out


def wifi_device():
    ok, out = nmcli(['-t', '-f', 'DEVICE,TYPE', 'device'])
    for line in out.splitlines() if ok else []:
        f = split_terse(line)
        if len(f) >= 2 and f[1] == 'wifi':
            return f[0]
    return None


def online():
    """True when the internet can really be reached: a name lookup and a connection to a public server."""
    try:
        socket.getaddrinfo('site.api.espn.com', 443)
    except OSError:
        return False
    for host in ('1.1.1.1', '8.8.8.8'):
        try:
            socket.create_connection((host, 53), timeout=4).close()
            return True
        except OSError:
            pass
    return False


def powersave_off():
    """Turn off Wi-Fi power saving on the network in use (it is what puts the chip to sleep)."""
    ok, out = nmcli(['-t', '-f', 'NAME,TYPE', 'connection', 'show', '--active'])
    for line in out.splitlines() if ok else []:
        f = split_terse(line)
        if len(f) >= 2 and f[1] in ('802-11-wireless', 'wifi'):
            done, msg = nm(['connection', 'modify', 'id', f[0], '802-11-wireless.powersave', '2'])
            log(f'Wi-Fi power saving off for {f[0]}: {"ok" if done else msg[-120:]}')


def watchdog():
    time.sleep(90)                       # let the desktop and Wi-Fi settle after starting up
    fails, last_fix, step = 0, 0.0, 0
    while True:
        if online():
            if fails >= 3:
                log('Internet is back.')
            fails, step = 0, 0
        else:
            fails += 1
            if fails >= 3 and time.time() - last_fix > 300:
                dev = wifi_device()
                if dev:
                    if step % 2 == 0:
                        ok, out = nm(['device', 'reconnect', dev], timeout=60)
                        log(f'No internet for {fails} min: reconnecting Wi-Fi ({dev}): {"ok" if ok else out[-120:]}')
                    else:
                        nm(['radio', 'wifi', 'off']); time.sleep(4)
                        ok, out = nm(['radio', 'wifi', 'on'])
                        log(f'Still no internet: switched the Wi-Fi radio off and on: {"ok" if ok else out[-120:]}')
                    step += 1
                    last_fix = time.time()
        time.sleep(60)


def wifi_forget(ssid):
    ok, out = nmcli(['connection', 'delete', 'id', ssid])
    return {'ok': ok, 'error': None if ok else 'Couldn’t forget that network.'}


# ======================= screen brightness =======================
BACKLIGHT = os.environ.get('SCORE_BACKLIGHT', '/sys/class/backlight')


def backlight():
    found = sorted(glob.glob(os.path.join(BACKLIGHT, '*', 'max_brightness')))
    return os.path.dirname(found[0]) if found else None


def brightness_get():
    d = backlight()
    if not d:
        return {'ok': False, 'error': 'No adjustable screen found.'}
    try:
        cur = int(open(os.path.join(d, 'brightness')).read())
        top = int(open(os.path.join(d, 'max_brightness')).read()) or 1
    except (OSError, ValueError):
        return {'ok': False, 'error': 'Couldn’t read the screen brightness.'}
    return {'ok': True, 'value': max(10, min(100, round(cur * 100 / top)))}


def brightness_set(pct):
    d = backlight()
    if not d:
        return {'ok': False, 'error': 'No adjustable screen found.'}
    try:
        pct = max(0, min(100, int(pct)))                    # 0 = the lowest the backlight goes (never off)
        top = int(open(os.path.join(d, 'max_brightness')).read()) or 1
    except (OSError, ValueError, TypeError):
        return {'ok': False, 'error': 'Bad brightness.'}
    val = str(1 if pct == 0 else max(1, round(top * pct / 100)))
    path = os.path.join(d, 'brightness')
    try:
        with open(path, 'w') as f:
            f.write(val)
    except PermissionError:
        # the setting belongs to the system; the Pi's main user may change it with sudo (no password on Raspberry Pi OS)
        try:
            p = subprocess.run(['sudo', '-n', 'tee', path], input=val, capture_output=True, text=True, timeout=5)
            if p.returncode != 0:
                return {'ok': False, 'error': 'Not allowed to change the brightness.'}
        except (OSError, subprocess.TimeoutExpired):
            return {'ok': False, 'error': 'Not allowed to change the brightness.'}
    except OSError:
        return {'ok': False, 'error': 'Couldn’t change the brightness.'}
    return {'ok': True, 'value': pct}


# ======================= artwork and fonts (assets/) =======================
ASSETS = os.path.join(HERE, 'assets')
ASSET_NAME = re.compile(r'^[a-z0-9][a-z0-9-]*\.(webp|png|woff|txt)$')
ASSET_TYPES = {'webp': 'image/webp', 'png': 'image/png', 'woff': 'font/woff', 'txt': 'text/plain; charset=utf-8'}
ASSET_MAGIC = {'webp': b'RIFF', 'png': b'\x89PNG', 'woff': b'wOFF'}


def asset_ok(name, data):
    ext = name.rsplit('.', 1)[-1]
    return len(data) > 64 and data.startswith(ASSET_MAGIC.get(ext, b''))


def get_asset(name):
    """The asset's bytes; one missing on the Pi (say, just after an update) is fetched once from the repository."""
    path = os.path.join(ASSETS, name)
    if os.path.exists(path):
        with open(path, 'rb') as f:
            return f.read()
    try:
        data = web_get(f'https://raw.githubusercontent.com/{REPO}/main/assets/{name}')
    except Exception:
        return None
    if not asset_ok(name, data):
        return None
    os.makedirs(ASSETS, exist_ok=True)
    write_atomic(path, data)
    return data


# ======================= app updates =======================
# New versions are published to a GitHub repository. The screen checks it, downloads the files from one exact
# commit, makes sure they're complete, keeps the current version as a backup, swaps them in and restarts.
REPO = os.environ.get('SCORE_REPO', 'IronMatt1595/scorescreen')
BACKUP = os.path.join(HERE, 'previous')
UPDATE_FILES = ('index.html', 'server.py', 'version.json')


def web_get(url, timeout=20):
    req = urllib.request.Request(url, headers={'User-Agent': 'ScoreScreen/1.0', 'Cache-Control': 'no-cache'})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def local_version():
    try:
        with open(os.path.join(HERE, 'version.json')) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def latest_release():
    sha = json.loads(web_get(f'https://api.github.com/repos/{REPO}/commits/main'))['sha']
    info = json.loads(web_get(f'https://raw.githubusercontent.com/{REPO}/{sha}/version.json'))
    return sha, info


def update_check():
    cur = local_version()
    has_backup = os.path.exists(os.path.join(BACKUP, 'index.html'))
    try:
        sha, info = latest_release()
    except Exception:
        return {'ok': False, 'error': 'Couldn’t reach the update service. Check the internet connection.',
                'current': cur.get('version') or 'unknown', 'hasBackup': has_backup}
    return {'ok': True, 'current': cur.get('version') or 'unknown', 'latest': info.get('version', ''),
            'notes': info.get('notes', ''), 'available': bool(info.get('version')) and info.get('version') != cur.get('version'),
            'hasBackup': has_backup}


def valid_files(files):
    html, srv, ver = files['index.html'], files['server.py'], files['version.json']
    if len(html) < 50000 or b'<title>Score Screen</title>' not in html or not html.rstrip().endswith(b'</html>'):
        return 'The new version of the app looks incomplete.'
    try:
        compile(srv, 'server.py', 'exec')
    except SyntaxError:
        return 'The new helper program has a mistake in it.'
    if b'def update_apply' not in srv:
        return 'The new helper program can’t update itself.'
    try:
        if not json.loads(ver).get('version'):
            raise ValueError
    except ValueError:
        return 'The new version number is missing.'
    return None


def write_atomic(path, data):
    tmp = path + '.new'
    with open(tmp, 'wb') as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def restart_soon():
    """Start this helper again (fresh code) a moment after answering."""
    def go():
        os.execv(sys.executable, [sys.executable, os.path.join(HERE, 'server.py')])
    threading.Timer(1.0, go).start()


def update_apply():
    try:
        sha, info = latest_release()
        if info.get('version') == local_version().get('version'):
            return {'ok': True, 'updated': False, 'version': info.get('version')}
        files = {n: web_get(f'https://raw.githubusercontent.com/{REPO}/{sha}/{n}') for n in UPDATE_FILES}
    except Exception:
        return {'ok': False, 'error': 'Couldn’t download the update. Check the internet connection and try again.'}
    problem = valid_files(files)
    if problem:
        return {'ok': False, 'error': problem + ' Nothing was changed.'}
    assets = {}
    try:
        for name in json.loads(files['version.json']).get('assets', []):
            if ASSET_NAME.match(name):
                data = web_get(f'https://raw.githubusercontent.com/{REPO}/{sha}/assets/{name}')
                if not asset_ok(name, data):
                    return {'ok': False, 'error': 'Some of the new pictures didn’t download properly. Nothing was changed.'}
                assets[name] = data
    except Exception:
        return {'ok': False, 'error': 'Couldn’t download the new pictures. Check the internet connection and try again.'}
    os.makedirs(BACKUP, exist_ok=True)
    for n in UPDATE_FILES:
        src = os.path.join(HERE, n)
        if os.path.exists(src):
            shutil.copy2(src, os.path.join(BACKUP, n))
    os.makedirs(ASSETS, exist_ok=True)
    for name, data in assets.items():
        write_atomic(os.path.join(ASSETS, name), data)
    for n in UPDATE_FILES:
        write_atomic(os.path.join(HERE, n), files[n])
    restart_soon()
    return {'ok': True, 'updated': True, 'version': info.get('version')}


def update_rollback():
    if not os.path.exists(os.path.join(BACKUP, 'index.html')):
        return {'ok': False, 'error': 'There’s no earlier version saved.'}
    for n in UPDATE_FILES:
        src = os.path.join(BACKUP, n)
        if os.path.exists(src):
            write_atomic(os.path.join(HERE, n), open(src, 'rb').read())
    shutil.rmtree(BACKUP, ignore_errors=True)
    restart_soon()
    return {'ok': True}


class Handler(BaseHTTPRequestHandler):
    server_version = 'ScoreScreen/1.0'

    def log_message(self, fmt, *args):     # keep the Pi's log quiet
        if os.environ.get('SCORE_DEBUG'):
            super().log_message(fmt, *args)

    def send_json(self, obj, code=200):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Cache-Control', 'no-store')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def local_only(self):
        if self.client_address[0] not in ('127.0.0.1', '::1'):
            self.send_json({'ok': False, 'error': 'This can only be done on the screen itself.'}, 403)
            return False
        return True

    def do_GET(self):
        path = self.path.split('?')[0]
        if path in ('/', '/index.html'):
            return self.serve_app()
        if path.startswith('/assets/'):
            return self.serve_asset(path[len('/assets/'):])
        for prefix, base in ESPN.items():
            if self.path.startswith(prefix):
                return self.proxy(base + self.path[len(prefix):])
        if path == '/api/brightness':
            return self.send_json(brightness_get()) if self.local_only() else None
        if path == '/api/update/check':
            return self.send_json(update_check()) if self.local_only() else None
        if path.startswith('/api/wifi/'):
            if not self.local_only():
                return
            action = path.rsplit('/', 1)[-1]
            if action == 'status':
                return self.send_json(wifi_status())
            if action == 'scan':
                return self.send_json(wifi_scan())
            if action == 'saved':
                return self.send_json(wifi_saved())
        self.send_error(404)

    def do_POST(self):
        path = self.path.split('?')[0]
        if path == '/api/brightness':
            if self.local_only():
                try:
                    length = min(int(self.headers.get('Content-Length') or 0), 256)
                    value = json.loads(self.rfile.read(length) or b'{}').get('value')
                except (ValueError, AttributeError):
                    value = None
                self.send_json(brightness_set(value))
            return
        if path in ('/api/update/apply', '/api/update/rollback'):
            if self.local_only():
                self.send_json(update_apply() if path.endswith('apply') else update_rollback())
            return
        if not path.startswith('/api/wifi/') or not self.local_only():
            return None if path.startswith('/api/wifi/') else self.send_error(404)
        try:
            length = min(int(self.headers.get('Content-Length') or 0), 4096)
            data = json.loads(self.rfile.read(length) or b'{}')
        except (ValueError, json.JSONDecodeError):
            return self.send_json({'ok': False, 'error': 'Bad request.'}, 400)
        action = path.rsplit('/', 1)[-1]
        ssid = str(data.get('ssid') or '')
        if action == 'connect':
            return self.send_json(wifi_connect(ssid, str(data.get('password') or ''), bool(data.get('hidden'))))
        if action == 'forget':
            return self.send_json(wifi_forget(ssid))
        self.send_error(404)

    def serve_asset(self, name):
        data = get_asset(name) if ASSET_NAME.match(name) else None
        if data is None:
            return self.send_error(404)
        self.send_response(200)
        self.send_header('Content-Type', ASSET_TYPES[name.rsplit('.', 1)[-1]])
        self.send_header('Cache-Control', 'max-age=86400')
        self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def serve_app(self):
        with open(APP_FILE, 'rb') as f:
            html = f.read()
        html = html.replace(b'<head>', b'<head>' + DEVICE_SNIPPET, 1)
        self.send_response(200)
        self.send_header('Content-Type', 'text/html; charset=utf-8')
        self.send_header('Cache-Control', 'no-store')
        self.send_header('Content-Length', str(len(html)))
        self.end_headers()
        self.wfile.write(html)

    def proxy(self, url):
        try:
            req = urllib.request.Request(url, headers={'User-Agent': 'ScoreScreen/1.0'})
            with urllib.request.urlopen(req, timeout=15) as r:
                body = r.read()
                code = r.status
        except urllib.error.HTTPError as e:
            body, code = e.read(), e.code
        except Exception:
            return self.send_json({'error': 'offline'}, 502)
        self.send_response(code)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Cache-Control', 'no-store')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)


if __name__ == '__main__':
    host = os.environ.get('SCORE_HOST', '0.0.0.0')   # 0.0.0.0 so a phone on the same Wi-Fi can open it too
    print(f'Score Screen running on http://localhost:{PORT}', file=sys.stderr)
    if not os.environ.get('SCORE_NO_WATCHDOG'):
        threading.Thread(target=powersave_off, daemon=True).start()
        threading.Thread(target=watchdog, daemon=True).start()
    ThreadingHTTPServer((host, PORT), Handler).serve_forever()
