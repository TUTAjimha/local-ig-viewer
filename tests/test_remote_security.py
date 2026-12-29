import importlib.util
import os
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]


def load_serve():
    spec = importlib.util.spec_from_file_location(
        'serve_local_album', ROOT / 'scripts' / 'serve_local_album.py')
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class RemoteSecurityTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.serve = load_serve()

    def test_tailscale_ip_range(self):
        self.assertTrue(self.serve.is_tailscale_ip('100.64.0.1'))
        self.assertTrue(self.serve.is_tailscale_ip('100.127.255.254'))
        self.assertFalse(self.serve.is_tailscale_ip('100.128.0.1'))
        self.assertFalse(self.serve.is_tailscale_ip('192.168.1.10'))
        self.assertFalse(self.serve.is_tailscale_ip('0.0.0.0'))
        self.assertFalse(self.serve.is_tailscale_ip('not-an-ip'))

    def test_sensitive_static_paths_blocked(self):
        for p in ('/xhs_cookie.txt', '/.git/config', '/ig_download_x.log',
                  '/.local-ig/remote_token', '/../xhs_cookie.txt',
                  '/%2e%2e/xhs_cookie.txt', '/sessionid.txt'):
            self.assertTrue(self.serve.is_sensitive_static_path(p), p)
        for p in ('/local-ig.html', '/VERSION', '/本地IG/角色1/1.jpg'):
            self.assertFalse(self.serve.is_sensitive_static_path(p), p)

    def test_remote_host_must_be_tailscale(self):
        serve = self.serve
        with mock.patch.object(serve, 'REMOTE_MODE', True), \
                mock.patch.dict(os.environ, {'LOCAL_IG_HOST': '0.0.0.0'}):
            with self.assertRaises(SystemExit):
                serve.resolve_host()
        with mock.patch.object(serve, 'REMOTE_MODE', True), \
                mock.patch.dict(os.environ, {'LOCAL_IG_HOST': '100.100.1.2'}):
            self.assertEqual(serve.resolve_host(), '100.100.1.2')

    def test_local_mode_host_unchanged(self):
        serve = self.serve
        with mock.patch.object(serve, 'REMOTE_MODE', False):
            self.assertEqual(serve.resolve_host(), serve.HOST)

    def test_path_within_allowed_roots_remote(self):
        serve = self.serve
        inside = str(serve.resolve_launch_dir() / '本地IG' / '角色1')
        with mock.patch.object(serve, 'REMOTE_MODE', True):
            self.assertTrue(serve.path_within_allowed_roots(inside))
            self.assertFalse(serve.path_within_allowed_roots('/etc/passwd'))
            self.assertFalse(serve.path_within_allowed_roots(
                str(serve.resolve_launch_dir() / '..' / 'outside')))
        with mock.patch.object(serve, 'REMOTE_MODE', False):
            self.assertTrue(serve.path_within_allowed_roots('/etc/passwd'))

    def test_installer_mode_only_by_explicit_flag(self):
        text = (ROOT / 'scripts' / 'serve_local_album.py').read_text(encoding='utf-8')
        self.assertIn("'--install-only' in sys.argv", text)
        self.assertNotIn("is_installer_mode = exe_name in", text)

    def test_tailscale_bat_uses_remote_switch_not_wildcard(self):
        text = (ROOT / '一鍵啟動相冊(Tailscale版).bat').read_text(encoding='utf-8')
        self.assertIn('LOCAL_IG_REMOTE=1', text)
        self.assertNotIn('0.0.0.0', text)

    def test_canonical_launcher_bat_exists(self):
        self.assertTrue((ROOT / '启动本地相册.bat').exists())
        self.assertFalse((ROOT / '启动本地相册_修复版.bat').exists())


if __name__ == '__main__':
    unittest.main()
