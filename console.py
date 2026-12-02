"""Loopback-only, dependency-free AgentRelay control panel."""
import argparse
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import secrets
import signal
import subprocess
import sys
import threading
import time
from urllib.error import URLError
from urllib.request import urlopen

from relay import DATA, VERSION, Relay, atomic, display_name, read, threads

PORT = 18769
BASE = 'http://127.0.0.1:%d' % PORT
CONSOLE_LABEL = 'com.frankchen.agentrelay.console'
BUILD = hashlib.sha256(b''.join(Path(__file__).with_name(n).read_bytes()
    for n in ('console.py', 'console.html', 'relay.py'))).hexdigest()


def revision(config):
    return hashlib.sha256(json.dumps(config, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


class Panel:
    def __init__(self, relay=None):
        self.relay = relay or Relay()
        self.token = secrets.token_urlsafe(32)
        self.instance = secrets.token_urlsafe(12)
        self.lock = threading.Lock()
        self.checking = False
        self.check_error = None

    def catalog(self):
        return [{'id': t['id'], 'name': display_name(t), 'project': Path(t['cwd']).name,
                 'updated_at': t.get('updated_at')} for t in threads(self.relay.home)]

    def state(self):
        with self.lock:
            config = self.relay.config()
            return {'version': VERSION, 'instance': self.instance, 'config': config, 'revision': revision(config),
                    'tasks': self.catalog(), 'status': read(self.relay.data / 'status.json', {}),
                    'checking': self.checking, 'check_error': self.check_error}

    def update(self, body):
        with self.lock:
            config = self.relay.config()
            if body.get('revision') != revision(config):
                raise ValueError('设置已在其他窗口变化。请刷新后重新选择。')
            if 'selected' in body:
                selected = body['selected']
                if (not isinstance(selected, list) or len(selected) > 2000
                    or any(not isinstance(s, str) for s in selected)):
                    raise ValueError('任务选择格式无效')
                known = {t['id'] for t in self.catalog()} | set(config['selected'])
                if not set(selected) <= known:
                    raise ValueError('部分对话已不可用，请刷新列表')
                config['selected'] = list(dict.fromkeys(selected))
            if 'enabled' in body:
                if not isinstance(body['enabled'], bool):
                    raise ValueError('守护开关格式无效')
                config['enabled'] = body['enabled']
            if config['enabled'] and not config['selected']:
                raise ValueError('开启守护至少需要一个已选任务；请先暂停守护再清空名单。')
            self.relay.save_config(config)
        return self.state()

    def check(self):
        with self.lock:
            if self.checking:
                return
            self.checking, self.check_error = True, None
        def run():
            try:
                self.relay.tick()
            except Exception as exc:
                self.check_error = str(exc)
            finally:
                with self.lock:
                    self.checking = False
        threading.Thread(target=run, daemon=True).start()


def handler(panel):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def send_body(self, code, value, kind='application/json; charset=utf-8'):
            body = value if isinstance(value, bytes) else json.dumps(value, ensure_ascii=False).encode()
            self.send_response(code)
            self.send_header('Content-Type', kind)
            self.send_header('Content-Length', str(len(body)))
            self.send_header('Cache-Control', 'no-store')
            self.send_header('X-Content-Type-Options', 'nosniff')
            self.send_header('X-Frame-Options', 'DENY')
            self.send_header('Referrer-Policy', 'no-referrer')
            self.end_headers()
            self.wfile.write(body)

        def local(self):
            return self.headers.get('Host') == '127.0.0.1:%d' % self.server.server_port

        def do_GET(self):
            if not self.local():
                self.send_body(403, {'error': '仅允许本机控制台访问'})
                return
            try:
                if self.path == '/health':
                    self.send_body(200, {'app': 'AgentRelay', 'version': VERSION, 'build': BUILD, 'pid': os.getpid()})
                elif self.path == '/':
                    html = Path(__file__).with_name('console.html').read_text()
                    html = html.replace('__PANEL_TOKEN__', panel.token).replace('__PANEL_INSTANCE__', panel.instance)
                    self.send_body(200, html.encode(), 'text/html; charset=utf-8')
                elif self.path == '/api/state':
                    self.send_body(200, panel.state())
                else:
                    self.send_body(404, {'error': '页面不存在'})
            except Exception as exc:
                self.send_body(500, {'error': '读取失败：' + str(exc)})

        def do_POST(self):
            origin = 'http://127.0.0.1:%d' % self.server.server_port
            if (not self.local() or self.headers.get('Origin') != origin
                or self.headers.get('X-AgentRelay-Token') != panel.token
                or self.headers.get('Content-Type') != 'application/json'):
                self.send_body(403, {'error': '请求验证失败，请重新打开控制台'})
                return
            try:
                length = int(self.headers.get('Content-Length', '0'))
                if not 0 < length <= 131072:
                    raise ValueError('请求大小无效')
                body = json.loads(self.rfile.read(length))
                if not isinstance(body, dict):
                    raise ValueError('请求格式无效')
                if self.path == '/api/config':
                    self.send_body(200, panel.update(body))
                elif self.path == '/api/check':
                    panel.check()
                    self.send_body(202, {'checking': True})
                else:
                    self.send_body(404, {'error': '操作不存在'})
            except (ValueError, TypeError) as exc:
                self.send_body(409, {'error': str(exc)})
            except Exception as exc:
                self.send_body(500, {'error': '操作失败：' + str(exc)})
    return Handler


def serve():
    server = ThreadingHTTPServer(('127.0.0.1', PORT), handler(Panel()))
    atomic(DATA / 'console-server.json', {'pid': os.getpid(), 'version': VERSION,
                                        'script': str(Path(__file__).resolve())})
    server.daemon_threads = True
    server.serve_forever()


def health():
    try:
        with urlopen(BASE + '/health', timeout=1) as response:
            return json.load(response)
    except (OSError, ValueError, URLError):
        return None


def console_plist():
    return Path.home() / 'Library/LaunchAgents' / (CONSOLE_LABEL + '.plist')


def console_job(runtime, data):
    return {'Label': CONSOLE_LABEL,
            'ProgramArguments': ['/usr/bin/python3', str(runtime / 'console.py'), 'serve'],
            'WorkingDirectory': str(runtime), 'RunAtLoad': True, 'KeepAlive': True,
            'ThrottleInterval': 10, 'ProcessType': 'Background',
            'StandardOutPath': str(data / 'console.log'),
            'StandardErrorPath': str(data / 'console.log')}


def verified_console_pid(current):
    marker = read(DATA / 'console-server.json', {})
    pid, script = marker.get('pid'), marker.get('script', '')
    if (current.get('app') != 'AgentRelay' or not isinstance(pid, int)
        or pid != current.get('pid') or Path(script).name != 'console.py'):
        raise RuntimeError('无法核验旧控制台进程，未关闭它。')
    command = subprocess.run(['/bin/ps', '-p', str(pid), '-o', 'command='],
                             capture_output=True, text=True, check=True).stdout.strip()
    if not command.endswith(script + ' serve'):
        raise RuntimeError('旧控制台进程信息已变化，未关闭它。')
    return pid


def stop_console():
    """Only stop the verified legacy process after its LaunchAgent is booted out."""
    current = health()
    if not current:
        return
    os.kill(verified_console_pid(current), signal.SIGTERM)
    for _ in range(30):
        if not health():
            return
        time.sleep(0.1)
    raise RuntimeError('旧控制台尚未退出，请稍后重试。')


def ensure_console():
    """Use launchd when installed; detached legacy startup is only for older installations."""
    current = health()
    if current and current.get('app') != 'AgentRelay':
        raise RuntimeError('控制台端口被其他程序占用，未操作该程序。')
    marker = read(DATA / 'console-server.json', {})
    matches = (current and current.get('version') == VERSION and current.get('build') == BUILD
               and marker.get('script') == str(Path(__file__).resolve()))
    if matches:
        return current
    process = None
    if console_plist().is_file():
        if current:
            verified_console_pid(current)
        command = ['launchctl', 'kickstart'] + (['-k'] if current else [])
        command.append('gui/' + str(os.getuid()) + '/' + CONSOLE_LABEL)
        result = subprocess.run(command, capture_output=True, text=True)
        if result.returncode != 0:
            raise RuntimeError('网页后台服务未能启动，请重新运行 install.py：' + result.stderr[:180])
    else:
        if current:
            stop_console()
        DATA.mkdir(parents=True, exist_ok=True)
        with (DATA / 'console.log').open('a') as log:
            process = subprocess.Popen([sys.executable, str(Path(__file__).resolve()), 'serve'],
                stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True)
    for _ in range(40):
        current = health()
        if (current and current.get('app') == 'AgentRelay' and current.get('version') == VERSION
            and current.get('build') == BUILD):
            return current
        if process is not None and process.poll() is not None:
            raise RuntimeError('本地控制台启动失败，请查看 ' + str(DATA / 'console.log'))
        time.sleep(0.1)
    raise RuntimeError('本地控制台启动超时，请查看 console.log')


def open_panel():
    ensure_console()
    subprocess.run(['/usr/bin/open', BASE], check=True)
    print('AgentRelay ' + VERSION + ' 控制台已打开：' + BASE)
    print('关闭浏览器不会停止守护。')


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('action', choices=['open', 'serve'], default='open', nargs='?')
    action = parser.parse_args().action
    try:
        serve() if action == 'serve' else open_panel()
    except (OSError, RuntimeError) as exc:
        print(str(exc), file=sys.stderr)
        raise SystemExit(1)
