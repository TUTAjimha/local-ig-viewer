"""自动更新接入主程序/界面的集成测试。

覆盖：接口鉴权（远程令牌）、自动检查开关、任务中延迟应用、
manifest 生成、mock 更新源端到端（检查→下载→校验→应用→版本变化→回滚）。
"""
import hashlib
import importlib.util
import json
import os
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from functools import partial
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
import updater  # noqa: E402


def load_serve():
    spec = importlib.util.spec_from_file_location(
        'serve_local_album', ROOT / 'scripts' / 'serve_local_album.py')
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


NEW_FILES = {
    'local-ig.html': b'<html>new version</html>',
    'VERSION': b'9.9.9\n',
    '_common.py': b'# new common\n',
}
BASE = 'https://github.com/TUTAjimha/local-ig-viewer/releases/download/v9.9.9'


def make_manifest(files=NEW_FILES, version='9.9.9', notes='测试更新日志'):
    return {
        'version': version,
        'min_exe_version': None,
        'released_at': '2026-12-29',
        'notes': notes,
        'hot_files': [
            {'path': name, 'sha256': sha(data), 'size': len(data),
             'url': f'{BASE}/{name}'}
            for name, data in files.items()
        ],
        'exe': None,
    }


class UpdateIntegrationTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.serve = load_serve()

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        base = Path(self.tmp.name)
        self.target = base / 'install'
        self.target.mkdir()
        (self.target / 'local-ig.html').write_bytes(b'<html>old</html>')
        (self.target / 'VERSION').write_text('3.0.65\n', encoding='utf-8')
        (self.target / '_common.py').write_bytes(b'# old common\n')
        self.config = base / 'cfg' / 'update_config.json'
        env = {
            'LOCAL_IG_UPDATE_CONFIG': str(self.config),
            'LOCAL_IG_UPDATE_TARGET_DIR': str(self.target),
        }
        env.pop('LOCAL_IG_AUTO_UPDATE', None)
        self._env = mock.patch.dict(os.environ, env)
        self._env.start()
        os.environ.pop('LOCAL_IG_AUTO_UPDATE', None)
        self.addCleanup(self._env.stop)
        serve = self.serve
        self._saved = (serve.UPDATE_FETCHER, serve.UPDATE_DOWNLOADER,
                       serve._UPDATE_MANIFEST, dict(serve._UPDATE_STATE),
                       dict(serve.IG_TASKS))
        serve.UPDATE_FETCHER = lambda url: make_manifest()
        serve.UPDATE_DOWNLOADER = (
            lambda url, dest: Path(dest).write_bytes(NEW_FILES[url.rsplit('/', 1)[-1]]))
        serve._UPDATE_MANIFEST = None
        serve._UPDATE_STATE.update({
            'status': 'idle', 'latest_version': None, 'notes': None,
            'error': None, 'progress': None, 'pending_apply': False,
            'backup_dir': None, 'can_hot_update': False,
            'needs_exe_update': False, 'last_check_manual': False,
        })
        serve.IG_TASKS.clear()
        # read_version 读启动目录/ROOT；测试里指向临时安装目录
        self._ver = mock.patch.object(
            serve, 'read_version',
            side_effect=lambda: (self.target / 'VERSION').read_text(
                encoding='utf-8').strip())
        self._ver.start()
        self.addCleanup(self._ver.stop)

    def tearDown(self):
        serve = self.serve
        (serve.UPDATE_FETCHER, serve.UPDATE_DOWNLOADER,
         serve._UPDATE_MANIFEST, state, tasks) = self._saved
        serve._UPDATE_STATE.clear()
        serve._UPDATE_STATE.update(state)
        serve.IG_TASKS.clear()
        serve.IG_TASKS.update(tasks)

    # ---- 开关 ----
    def test_auto_check_default_on_and_toggle_persists(self):
        serve = self.serve
        self.assertTrue(serve.load_update_config()['auto_check'])
        result = serve.set_auto_update(False)
        self.assertTrue(result['ok'])
        self.assertFalse(serve.load_update_config()['auto_check'])
        self.assertFalse(result['update']['auto_check'])
        serve.set_auto_update(True)
        self.assertTrue(serve.load_update_config()['auto_check'])

    def test_auto_check_skipped_when_off_no_request(self):
        serve = self.serve
        serve.set_auto_update(False)
        calls = []
        serve.UPDATE_FETCHER = lambda url: calls.append(url) or make_manifest()
        result = serve.check_for_update(manual=False)
        self.assertTrue(result.get('skipped'))
        self.assertEqual(calls, [])
        # 手动检查不受开关影响
        result = serve.check_for_update(manual=True)
        self.assertTrue(result['ok'])
        self.assertEqual(len(calls), 1)
        self.assertEqual(result['update']['status'], 'available')
        self.assertEqual(result['update']['latest_version'], '9.9.9')
        self.assertEqual(result['update']['notes'], '测试更新日志')

    def test_auto_check_failure_silent_manual_visible(self):
        serve = self.serve

        def boom(url):
            raise RuntimeError('offline')

        serve.UPDATE_FETCHER = boom
        auto = serve.check_for_update(manual=False)
        self.assertTrue(auto['ok'])  # 静默，不报错打扰
        self.assertIn('offline', auto['silent_error'])
        manual = serve.check_for_update(manual=True)
        self.assertFalse(manual['ok'])
        self.assertIn('offline', manual['error'])
        self.assertTrue(manual['update']['last_check_manual'])

    # ---- 任务中延迟 ----
    def test_apply_deferred_while_task_running_then_applies(self):
        serve = self.serve
        serve.check_for_update(manual=True)

        class FakeProc:
            def __init__(self):
                self.running = True

            def poll(self):
                return None if self.running else 0

        proc = FakeProc()
        serve.IG_TASKS[4242] = {'proc': proc, 'log': 'x.log', 'log_file': None}
        result = serve.apply_update()
        self.assertTrue(result['ok'])
        self.assertTrue(result['deferred'])
        self.assertEqual((self.target / 'VERSION').read_text().strip(), '3.0.65')
        self.assertTrue(serve.update_pending_path().exists())
        # 任务结束，watcher 应自动应用
        proc.running = False
        deadline = time.time() + 15
        while time.time() < deadline:
            if serve.update_status_payload()['status'] == 'applied':
                break
            time.sleep(0.2)
        self.assertEqual(serve.update_status_payload()['status'], 'applied')
        self.assertEqual((self.target / 'VERSION').read_text().strip(), '9.9.9')

    def test_rollback_blocked_while_task_running(self):
        serve = self.serve

        class FakeProc:
            def poll(self):
                return None

        serve.IG_TASKS[1] = {'proc': FakeProc(), 'log': 'x', 'log_file': None}
        result = serve.rollback_update()
        self.assertFalse(result['ok'])
        self.assertTrue(result['deferred'])

    # ---- manifest 生成 ----
    def test_make_update_manifest(self):
        spec = importlib.util.spec_from_file_location(
            'make_update_manifest', ROOT / 'scripts' / 'make_update_manifest.py')
        maker = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(maker)
        zip_path = Path(self.tmp.name) / 'LocalAlbum-9.9.9-win64.zip'
        zip_path.write_bytes(b'fake zip')
        manifest = maker.build_manifest(
            ROOT, BASE, notes='日志', exe_zip=zip_path)
        self.assertEqual(manifest['version'],
                         (ROOT / 'VERSION').read_text().strip())
        paths = {e['path'] for e in manifest['hot_files']}
        self.assertIn('local-ig.html', paths)
        self.assertIn('VERSION', paths)
        for entry in manifest['hot_files']:
            data = (ROOT / entry['path']).read_bytes()
            self.assertEqual(entry['sha256'], sha(data))
            self.assertEqual(entry['size'], len(data))
        self.assertEqual(manifest['exe']['file'], zip_path.name)
        self.assertEqual(manifest['exe']['sha256'], sha(b'fake zip'))
        # 纯热更新：exe 占位为 null
        hot_only = maker.build_manifest(ROOT, BASE)
        self.assertIsNone(hot_only['exe'])

    # ---- HTTP 接口 + 鉴权 + 端到端 ----
    def _start_server(self, remote=False, token=''):
        serve = self.serve
        handler = partial(serve.QuietHandler, directory=str(self.target))
        httpd = ThreadingHTTPServer(('127.0.0.1', 0), handler)
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        patches = [
            mock.patch.object(serve, 'REMOTE_MODE', remote),
            mock.patch.object(serve, 'REMOTE_TOKEN', token),
        ]
        for patcher in patches:
            patcher.start()
            self.addCleanup(patcher.stop)
        thread.start()
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)
        return httpd.server_address[1]

    def _post(self, port, path, body=None, token=None):
        req = urllib.request.Request(
            f'http://127.0.0.1:{port}{path}',
            data=json.dumps(body or {}).encode('utf-8'),
            headers={'Content-Type': 'application/json',
                     **({'X-Local-IG-Token': token} if token else {})},
            method='POST')
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return resp.status, json.loads(resp.read().decode('utf-8'))
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode('utf-8'))

    def test_update_endpoints_require_token_in_remote_mode(self):
        port = self._start_server(remote=True, token='secret-token')
        for path in ('/__update_status__', '/__check_update__',
                     '/__apply_update__', '/__rollback_update__',
                     '/__set_auto_update__'):
            status, _ = self._post(port, path, {'enabled': True})
            self.assertEqual(status, 401, path)
            status, _ = self._post(port, path, {'enabled': True}, token='wrong')
            self.assertEqual(status, 401, path)
        status, data = self._post(port, '/__update_status__', token='secret-token')
        self.assertEqual(status, 200)
        self.assertTrue(data['ok'])

    def test_end_to_end_mock_update_and_rollback(self):
        port = self._start_server(remote=False)
        status, data = self._post(port, '/__check_update__')
        self.assertEqual(status, 200)
        self.assertEqual(data['update']['status'], 'available')
        self.assertEqual(data['update']['current_version'], '3.0.65')
        self.assertEqual(data['update']['latest_version'], '9.9.9')

        status, data = self._post(port, '/__apply_update__')
        self.assertEqual(status, 200)
        self.assertTrue(data['ok'])
        deadline = time.time() + 15
        update = {}
        while time.time() < deadline:
            _, data = self._post(port, '/__update_status__')
            update = data['update']
            if update['status'] in ('applied', 'error'):
                break
            time.sleep(0.1)
        self.assertEqual(update['status'], 'applied', update)
        self.assertEqual(update['current_version'], '9.9.9')
        self.assertEqual((self.target / 'local-ig.html').read_bytes(),
                         NEW_FILES['local-ig.html'])
        self.assertTrue(update['backup_dir'])

        status, data = self._post(port, '/__rollback_update__')
        self.assertEqual(status, 200)
        self.assertTrue(data['ok'])
        self.assertEqual(data['update']['status'], 'rolled_back')
        self.assertEqual(data['update']['current_version'], '3.0.65')
        self.assertEqual((self.target / 'local-ig.html').read_bytes(),
                         b'<html>old</html>')

    def test_ui_update_entrypoints_exist(self):
        html = (ROOT / 'local-ig.html').read_text(encoding='utf-8', errors='replace')
        for marker in ('id="btnUpdate"', 'id="updateModal"', 'id="btnCheckUpdate"',
                       'id="btnApplyUpdate"', 'id="btnRollbackUpdate"',
                       'id="updateAutoCheck"', 'id="welcomeVersion"',
                       '/__check_update__', '/__apply_update__',
                       '/__update_status__', '/__set_auto_update__',
                       'min(92vw,480px)'):
            self.assertIn(marker, html, marker)


if __name__ == '__main__':
    unittest.main()
