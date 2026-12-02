import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from console import Panel, handler, revision
import console
from http.server import ThreadingHTTPServer
from relay import atomic, read


class FakeRelay:
    def __init__(self, root):
        self.data, self.home = root, root
        self.checks = 0
        self.save_config({'enabled': True, 'selected': ['homepage'], 'message': '继续', 'extra': 'keep'})

    def config(self):
        return read(self.data / 'config.json', {})

    def save_config(self, config):
        atomic(self.data / 'config.json', config)

    def tick(self):
        self.checks += 1


class ConsoleTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.relay = FakeRelay(Path(self.tmp.name))
        self.panel = Panel(self.relay)
        self.catalog = [
            {'id': 'homepage', 'name': '更新示例首页', 'project': 'Demo'},
            {'id': 'links', 'name': '链接检查', 'project': 'APP'},
            {'id': 'links2', 'name': '链接检查', 'project': 'Other'},
        ]
        self.panel.catalog = lambda: self.catalog

    def tearDown(self):
        self.tmp.cleanup()

    def test_reading_panel_preserves_all_config_and_never_checks(self):
        before = self.relay.config()
        self.panel.state(); self.panel.state()
        self.assertEqual(self.relay.config(), before)
        self.assertEqual(self.relay.checks, 0)

    def test_multi_selection_persists_by_id_and_preserves_guard_and_message(self):
        state = self.panel.state()
        self.panel.update({'revision': state['revision'], 'selected': ['homepage', 'links', 'links2']})
        self.assertEqual(self.relay.config(), {'enabled': True, 'selected': ['homepage', 'links', 'links2'],
                                             'message': '继续', 'extra': 'keep'})
        self.assertEqual(self.relay.checks, 0)

    def test_remove_one_preserves_other_selected_tasks(self):
        self.relay.save_config({'enabled': True, 'selected': ['homepage', 'links'], 'message': '继续'})
        self.panel.update({'revision': self.panel.state()['revision'], 'selected': ['links']})
        self.assertEqual(self.relay.config()['selected'], ['links'])

    def test_stale_window_cannot_overwrite_later_changes(self):
        old = self.panel.state()['revision']
        self.panel.update({'revision': old, 'enabled': False})
        with self.assertRaisesRegex(ValueError, '其他窗口'):
            self.panel.update({'revision': old, 'selected': ['links']})
        self.assertFalse(self.relay.config()['enabled'])
        self.assertEqual(self.relay.config()['selected'], ['homepage'])

    def test_unknown_ids_rejected_without_partial_write(self):
        before = self.relay.config()
        with self.assertRaises(ValueError):
            self.panel.update({'revision': revision(before), 'selected': ['links', 'missing']})
        self.assertEqual(before, self.relay.config())

    def test_missing_selected_conversation_remains_until_explicit_removal(self):
        self.catalog = [t for t in self.catalog if t['id'] != 'homepage']
        self.panel.update({'revision': self.panel.state()['revision'], 'selected': ['homepage', 'links']})
        self.assertEqual(self.relay.config()['selected'], ['homepage', 'links'])

    def test_empty_list_requires_pausing_guard(self):
        with self.assertRaisesRegex(ValueError, '先暂停'):
            self.panel.update({'revision': self.panel.state()['revision'], 'selected': []})
        self.panel.update({'revision': self.panel.state()['revision'], 'enabled': False})
        self.panel.update({'revision': self.panel.state()['revision'], 'selected': []})
        with self.assertRaises(ValueError):
            self.panel.update({'revision': self.panel.state()['revision'], 'enabled': True})

    def test_invalid_input_never_overwrites_settings(self):
        before = self.relay.config()
        for change in ({'selected': 'homepage'}, {'selected': [None]}, {'enabled': 'false'}):
            with self.assertRaises(ValueError):
                self.panel.update({'revision': revision(before), **change})
        self.assertEqual(self.relay.config(), before)

    def test_duplicate_check_clicks_share_one_worker(self):
        entered, release = threading.Event(), threading.Event()
        def tick():
            self.relay.checks += 1
            entered.set(); release.wait(2)
        self.relay.tick = tick
        self.panel.check(); entered.wait(1)
        self.panel.check()
        self.assertEqual(self.relay.checks, 1)
        release.set()

    def test_http_origin_token_and_host_are_required_for_writes(self):
        server = ThreadingHTTPServer(('127.0.0.1', 0), handler(self.panel))
        thread = threading.Thread(target=server.serve_forever, daemon=True); thread.start()
        base = 'http://127.0.0.1:%d' % server.server_port
        try:
            original = self.relay.config()
            body = json.dumps({'revision': revision(original), 'enabled': False}).encode()
            headers = {'Content-Type': 'application/json', 'Origin': base,
                       'X-AgentRelay-Token': self.panel.token}
            for changed in ({'Origin': 'https://example.com'}, {'X-AgentRelay-Token': 'invalid'},
                            {'Host': 'attacker.example'}, {'Content-Type': 'text/plain'}):
                with self.assertRaises(HTTPError) as failure:
                    urlopen(Request(base + '/api/config', data=body, headers={**headers, **changed}))
                self.assertEqual(failure.exception.code, 403)
            self.assertEqual(self.relay.config(), original)
            with urlopen(Request(base + '/api/config', data=body, headers=headers)) as response:
                self.assertFalse(json.load(response)['config']['enabled'])
            with urlopen(base + '/') as response:
                html = response.read().decode()
                self.assertIn('保存选择', html)
                self.assertNotIn('__PANEL_TOKEN__', html)
                self.assertEqual(response.headers['X-Frame-Options'], 'DENY')
            with self.assertRaises(HTTPError) as failure:
                urlopen(base + '/../../config.json')
            self.assertEqual(failure.exception.code, 404)
        finally:
            server.shutdown(); server.server_close(); thread.join(2)

    def test_open_reuses_current_build_without_starting_duplicate_service(self):
        atomic(self.relay.data / 'console-server.json', {'pid': 123, 'script': str(Path(console.__file__).resolve())})
        with patch('console.DATA', self.relay.data), patch('console.health', return_value={
            'app': 'AgentRelay', 'version': console.VERSION, 'build': console.BUILD, 'pid': 123}), \
            patch('console.subprocess.Popen') as start, patch('console.subprocess.run') as run:
            console.open_panel()
            start.assert_not_called()
            self.assertEqual(run.call_args.args[0], ['/usr/bin/open', console.BASE])

    def test_old_console_with_mismatched_process_marker_is_not_killed(self):
        atomic(self.relay.data / 'console-server.json', {'pid': 456, 'script': '/old/console.py'})
        with patch('console.DATA', self.relay.data), patch('console.health', return_value={
            'app': 'AgentRelay', 'version': 'old', 'pid': 123}), patch('console.os.kill') as kill:
            with self.assertRaisesRegex(RuntimeError, '无法核验'):
                console.open_panel()
            kill.assert_not_called()


class ManagedConsoleTests(unittest.TestCase):
    def test_console_launchagent_runs_on_login_and_restarts_after_exit(self):
        job = console.console_job(Path('/runtime/current'), Path('/local/data'))
        self.assertTrue(job['RunAtLoad'])
        self.assertTrue(job['KeepAlive'])
        self.assertGreaterEqual(job['ThrottleInterval'], 5)
        self.assertEqual(job['ProgramArguments'][-1], 'serve')
        self.assertNotIn('StartInterval', job)

    def test_missing_managed_console_kickstarts_without_detached_duplicate(self):
        with tempfile.TemporaryDirectory() as tmp:
            plist = Path(tmp) / 'console.plist'; plist.touch()
            ready = {'app': 'AgentRelay', 'version': console.VERSION, 'build': console.BUILD}
            with patch('console.console_plist', return_value=plist), \
                patch('console.health', side_effect=[None, ready]), \
                patch('console.subprocess.run') as run, patch('console.subprocess.Popen') as start:
                run.return_value.returncode = 0
                self.assertEqual(console.ensure_console(), ready)
                self.assertEqual(run.call_args.args[0][0:2], ['launchctl', 'kickstart'])
                self.assertNotIn('-k', run.call_args.args[0])
                start.assert_not_called()

    def test_managed_update_restarts_verified_service(self):
        with tempfile.TemporaryDirectory() as tmp:
            plist = Path(tmp) / 'console.plist'; plist.touch()
            old = {'app': 'AgentRelay', 'version': 'old', 'pid': 123}
            ready = {'app': 'AgentRelay', 'version': console.VERSION, 'build': console.BUILD}
            with patch('console.console_plist', return_value=plist), \
                patch('console.health', side_effect=[old, ready]), \
                patch('console.verified_console_pid', return_value=123) as verify, \
                patch('console.subprocess.run') as run, patch('console.subprocess.Popen') as start:
                run.return_value.returncode = 0
                console.ensure_console()
                verify.assert_called_once_with(old)
                self.assertIn('-k', run.call_args.args[0])
                start.assert_not_called()

    def test_managed_start_failure_does_not_spawn_an_extra_server(self):
        with tempfile.TemporaryDirectory() as tmp:
            plist = Path(tmp) / 'console.plist'; plist.touch()
            with patch('console.console_plist', return_value=plist), patch('console.health', return_value=None), \
                patch('console.subprocess.run') as run, patch('console.subprocess.Popen') as start:
                run.return_value.returncode = 1; run.return_value.stderr = 'not loaded'
                with self.assertRaisesRegex(RuntimeError, 'install.py'):
                    console.ensure_console()
                start.assert_not_called()


if __name__ == '__main__':
    unittest.main()
