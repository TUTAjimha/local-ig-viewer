from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import os
import secrets
import socket
import subprocess
import sys
import shutil
import zlib
import time
import threading
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
import multiprocessing
from collections import deque
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

# 让 `python scripts/serve_local_album.py` 也能 import 仓库根目录的 _common 等模块
# （sys.path[0] 是 scripts/，不含仓库根目录，此前会 ModuleNotFoundError 崩溃）。
for _p in (Path(__file__).resolve().parent, Path(__file__).resolve().parents[1]):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

DEFAULT_PORT = int(os.environ.get('LOCAL_IG_PORT', '8765'))
DEFAULT_PORT_ATTEMPTS = int(os.environ.get('LOCAL_IG_PORT_ATTEMPTS', '100'))
# 远程模式：显式开关才启用。默认本机模式绑 127.0.0.1、无鉴权、行为不变。
REMOTE_MODE = os.environ.get('LOCAL_IG_REMOTE', '').strip() == '1' or '--remote' in sys.argv
HOST = os.environ.get('LOCAL_IG_HOST', '127.0.0.1')
REMOTE_TOKEN = ''  # 远程模式启动时填充
_AUTH_FAILURES: dict[str, list[float]] = {}
TAILSCALE_NET = ipaddress.ip_network('100.64.0.0/10')
LOCAL_IG_BOOTSTRAP_DIR = os.environ.get('LOCAL_IG_BOOTSTRAP_DIR', '本地IG')
LOCAL_IG_ROLE_DIRS = ['角色1', '角色2']
LOCAL_IG_OPENER_EXE_NAME = os.environ.get('LOCAL_IG_OPENER_EXE_NAME', '打开本地IG.exe')
BOOTSTRAP_SYNC_FILES = ['ig_download.py', 'xhs_download.py', 'flat_convert.py', 'hhcat_convert.py', 'APP - deep-translator.py', '_common.py', 'VERSION']
STANDARD_SECOND_LEVEL_FOLDERS = [
    '人', '人-合照', '人-自拍', '人-摆拍',
    '工作', '工作-办公室', '工作-出差', '工作-饭局',
    '吃喝', '吃喝-下午茶', '吃喝-办公室', '吃喝-午', '吃喝-早', '吃喝-早午', '吃喝-宵夜', '吃喝-家', '吃喝-晚',
    '行', '行-出海', '行-自驾', '行-航班',
    '住', '住-家', '住-旅店',
    '玩乐', '玩乐-山林', '玩乐-市区', '玩乐-旅行', '玩乐-海边',
    '未分类',
]


def has_required_assets(base: Path) -> bool:
    return (base / 'local-ig.html').exists()


def read_version() -> str:
    for base in (resolve_launch_dir(), ROOT):
        try:
            v = (base / 'VERSION').read_text(encoding='utf-8').strip()
            if v:
                return v
        except OSError:
            continue
    return '0.0.0'


def resolve_launch_dir() -> Path:
    if getattr(sys, 'frozen', False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parents[1]


def ensure_bootstrap_local_ig(base: Path) -> tuple[Path, list[Path]]:
    root = base / LOCAL_IG_BOOTSTRAP_DIR
    root.mkdir(parents=True, exist_ok=True)

    created_roles: list[Path] = []
    for role in LOCAL_IG_ROLE_DIRS:
        role_dir = root / role
        role_dir.mkdir(parents=True, exist_ok=True)
        for name in STANDARD_SECOND_LEVEL_FOLDERS:
            (role_dir / name).mkdir(parents=True, exist_ok=True)
        created_roles.append(role_dir)

    # Keep a copy of launcher in 本地IG for one-folder usage.
    # Always overwrite to avoid stale nested exe after launcher upgrades.
    try:
        if getattr(sys, 'frozen', False):
            src_exe = Path(sys.executable).resolve()
            dst_exe = root / LOCAL_IG_OPENER_EXE_NAME
            dst_exe.write_bytes(src_exe.read_bytes())
    except Exception:
        pass

    # Sync bundled helper scripts into 本地IG so one-click actions can run there.
    for name in BOOTSTRAP_SYNC_FILES:
        src = ROOT / name
        dst = root / name
        try:
            if src.exists() and src.is_file():
                dst.write_bytes(src.read_bytes())
        except Exception:
            pass

    return root, created_roles


def sync_runtime_files_to_dir(target_dir: Path) -> None:
    """Always sync bundled helper scripts to target_dir (best effort)."""
    for name in BOOTSTRAP_SYNC_FILES:
        src = ROOT / name
        dst = target_dir / name
        try:
            if src.exists() and src.is_file():
                dst.write_bytes(src.read_bytes())
        except Exception:
            pass


def resolve_root() -> Path:
    env_root = os.environ.get('LOCAL_IG_ROOT', '').strip()
    if env_root:
        p = Path(env_root).expanduser()
        if p.exists() and has_required_assets(p):
            return p

    candidates: list[Path] = []

    # 💡 外部文件優先：允許用戶在 exe 同級或工作目錄下直接更換 local-ig.html 進行網頁熱更新，而無需重新編譯打包 EXE
    candidates.append(Path(sys.executable).resolve().parent)
    candidates.append(Path.cwd().resolve())
    candidates.append(Path(__file__).resolve().parents[1])

    # 如果外部沒有，才使用 PyInstaller 內置打包的默認資源
    if getattr(sys, 'frozen', False):
        mei = getattr(sys, '_MEIPASS', None)
        if mei:
            candidates.append(Path(mei).resolve())

    for candidate in candidates:
        if has_required_assets(candidate):
            return candidate

    # Last fallback to keep behavior predictable, even when assets are missing.
    return candidates[0]


ROOT = resolve_root()
STATUS_FILE = os.environ.get('LOCAL_IG_STATUS_FILE', '').strip()
NO_BROWSER = os.environ.get('LOCAL_IG_NO_BROWSER', '').strip() == '1'
def default_instance_lock_port() -> int:
    base = 38000
    span = 2000
    launch_dir = str(resolve_launch_dir()).lower()
    offset = zlib.crc32(launch_dir.encode('utf-8')) % span
    return base + offset


INSTANCE_LOCK_PORT = int(os.environ.get('LOCAL_IG_INSTANCE_LOCK_PORT', str(default_instance_lock_port())))
INSTANCE_LOCK_SOCKET: socket.socket | None = None
IG_TASKS: dict[int, dict[str, Any]] = {}


# ---------------- 自动更新（热更新层接入） ----------------
# 默认本机行为不变：启动后台检查（可关），失败静默；只有界面手动
# 检查/应用时才把结果与失败原因展示给用户。远程模式下更新接口与
# 其他 POST 接口一样走令牌鉴权（do_POST 统一校验）。

try:
    import updater as _updater
except Exception:  # pragma: no cover - updater 缺失时更新功能整体禁用
    _updater = None

UPDATE_MANIFEST_URL = os.environ.get(
    'LOCAL_IG_UPDATE_MANIFEST_URL',
    'https://github.com/TUTAjimha/local-ig-viewer/releases/latest/download/update-manifest.json',
).strip()
# 测试注入点：UPDATE_FETCHER(url) -> manifest dict；UPDATE_DOWNLOADER(url, dest)。
UPDATE_FETCHER = None
UPDATE_DOWNLOADER = None

_UPDATE_LOCK = threading.Lock()
_UPDATE_STATE: dict[str, Any] = {
    'status': 'idle',  # idle|checking|available|up_to_date|applying|applied|deferred|rolled_back|error
    'current_version': None,
    'latest_version': None,
    'notes': None,
    'released_at': None,
    'needs_exe_update': False,
    'can_hot_update': False,
    'exe': None,
    'progress': None,  # {phase, done, total, file}
    'error': None,
    'last_checked_at': None,
    'last_check_manual': False,
    'pending_apply': False,
    'backup_dir': None,
}
_UPDATE_MANIFEST: dict[str, Any] | None = None
_UPDATE_THREAD: threading.Thread | None = None


def update_config_path() -> Path:
    env = os.environ.get('LOCAL_IG_UPDATE_CONFIG', '').strip()
    if env:
        return Path(env).expanduser()
    return Path.home() / '.local-ig' / 'update_config.json'


def update_pending_path() -> Path:
    return update_config_path().parent / 'update_pending.json'


def load_update_config() -> dict[str, Any]:
    config: dict[str, Any] = {'auto_check': True}
    try:
        raw = json.loads(update_config_path().read_text(encoding='utf-8'))
        if isinstance(raw, dict) and isinstance(raw.get('auto_check'), bool):
            config['auto_check'] = raw['auto_check']
    except (OSError, json.JSONDecodeError):
        pass
    env = os.environ.get('LOCAL_IG_AUTO_UPDATE', '').strip()
    if env in ('0', '1'):
        config['auto_check'] = env == '1'
    return config


def set_auto_update(enabled: bool) -> dict[str, Any]:
    """保存自动检查开关；关后启动不再自动检查（手动检查不受影响）。"""
    path = update_config_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({'auto_check': bool(enabled)}, ensure_ascii=False),
                        encoding='utf-8')
    except OSError as exc:
        return {'ok': False, 'error': f'保存更新设置失败: {exc}', 'update': update_status_payload()}
    return {'ok': True, 'update': update_status_payload()}


def update_target_dir() -> Path:
    """热更新文件落点：exe 同级目录（外部文件优先层）；开发模式即仓库根。"""
    env = os.environ.get('LOCAL_IG_UPDATE_TARGET_DIR', '').strip()
    if env:
        return Path(env).expanduser()
    launch = resolve_launch_dir()
    if (launch / 'VERSION').exists() or (launch / 'local-ig.html').exists():
        return launch
    return ROOT


def has_running_tasks() -> bool:
    """是否有下载/转换等后台任务在跑（应用更新前必须等它们结束）。"""
    for task in list(IG_TASKS.values()):
        proc = task.get('proc')
        if proc is not None and proc.poll() is None:
            return True
    return False


def _set_update_state(**fields: Any) -> None:
    with _UPDATE_LOCK:
        _UPDATE_STATE.update(fields)


def update_status_payload() -> dict[str, Any]:
    with _UPDATE_LOCK:
        state = dict(_UPDATE_STATE)
    state['current_version'] = read_version()
    state['auto_check'] = load_update_config()['auto_check']
    state['tasks_running'] = has_running_tasks()
    state['update_available'] = state['status'] in ('available', 'deferred')
    return state


def _save_pending_manifest(manifest: dict[str, Any]) -> None:
    try:
        path = update_pending_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(manifest, ensure_ascii=False), encoding='utf-8')
    except OSError:
        pass


def _load_pending_manifest() -> dict[str, Any] | None:
    try:
        raw = json.loads(update_pending_path().read_text(encoding='utf-8'))
        return _updater.validate_manifest(raw) if _updater else None
    except Exception:
        return None


def _clear_pending_manifest() -> None:
    try:
        update_pending_path().unlink()
    except OSError:
        pass


def check_for_update(manual: bool = False) -> dict[str, Any]:
    """检查更新。自动检查（manual=False）失败/离线静默，只记状态不打扰；
    且自动检查开关关闭时直接跳过、绝不发请求。"""
    if _updater is None:
        result = {'ok': False, 'error': '更新模块不可用', 'update': update_status_payload()}
        return result
    if not manual and not load_update_config()['auto_check']:
        return {'ok': True, 'skipped': True, 'update': update_status_payload()}
    _set_update_state(status='checking', error=None, last_check_manual=manual)
    try:
        if UPDATE_FETCHER is not None:
            manifest = _updater.validate_manifest(UPDATE_FETCHER(UPDATE_MANIFEST_URL))
        else:
            manifest = _updater.fetch_manifest(UPDATE_MANIFEST_URL)
        info = _updater.check_update(read_version(), manifest)
    except Exception as exc:
        _set_update_state(
            status='error', error=str(exc),
            last_checked_at=time.strftime('%Y-%m-%d %H:%M:%S'),
            last_check_manual=manual,
        )
        if manual:
            return {'ok': False, 'error': str(exc), 'update': update_status_payload()}
        return {'ok': True, 'silent_error': str(exc), 'update': update_status_payload()}
    global _UPDATE_MANIFEST
    with _UPDATE_LOCK:
        _UPDATE_MANIFEST = manifest
    _set_update_state(
        status='available' if info['needs_update'] else 'up_to_date',
        latest_version=info['latest_version'],
        notes=info['notes'],
        released_at=info['released_at'],
        needs_exe_update=info['needs_exe_update'],
        can_hot_update=info['can_hot_update'],
        exe=manifest.get('exe'),
        error=None,
        last_checked_at=time.strftime('%Y-%m-%d %H:%M:%S'),
        last_check_manual=manual,
    )
    return {'ok': True, 'update': update_status_payload()}


def _apply_update_worker(manifest: dict[str, Any]) -> None:
    def _progress(phase: str, done: int, total: int, name: str) -> None:
        _set_update_state(progress={'phase': phase, 'done': done, 'total': total, 'file': name})

    _set_update_state(status='applying', error=None,
                      progress={'phase': 'downloading', 'done': 0,
                                'total': len(manifest.get('hot_files') or []), 'file': None})
    try:
        result = _updater.apply_hot_update(
            manifest, update_target_dir(),
            downloader=UPDATE_DOWNLOADER, current_version=read_version(),
            progress_callback=_progress,
        )
    except Exception as exc:
        _set_update_state(status='error', error=str(exc), progress=None, pending_apply=False)
        return
    _clear_pending_manifest()
    # 同步到「本地IG」子目录，让从子目录启动的实例也用新脚本。
    try:
        bootstrap = resolve_launch_dir() / LOCAL_IG_BOOTSTRAP_DIR
        if bootstrap.is_dir():
            sync_runtime_files_to_dir(bootstrap)
    except Exception:
        pass
    _set_update_state(
        status='applied', progress=None, pending_apply=False,
        latest_version=result['version'], backup_dir=result.get('backup_dir'),
        can_hot_update=False, error=None,
    )


def _start_apply_thread(manifest: dict[str, Any]) -> None:
    global _UPDATE_THREAD
    _UPDATE_THREAD = threading.Thread(
        target=_apply_update_worker, args=(manifest,), daemon=True, name='local-ig-update')
    _UPDATE_THREAD.start()


def _deferred_watcher(interval: float = 2.0) -> None:
    """任务中延迟应用：等任务全部结束后再应用（下次启动也会处理）。"""
    while True:
        time.sleep(interval)
        with _UPDATE_LOCK:
            pending = _UPDATE_STATE.get('pending_apply')
            manifest = _UPDATE_MANIFEST
        if not pending or manifest is None:
            return
        if not has_running_tasks():
            _set_update_state(pending_apply=False)
            _start_apply_thread(manifest)
            return


def apply_update() -> dict[str, Any]:
    """应用热更新：有任务在跑只登记待应用并提示，绝不中途替换脚本。"""
    if _updater is None:
        return {'ok': False, 'error': '更新模块不可用', 'update': update_status_payload()}
    with _UPDATE_LOCK:
        manifest = _UPDATE_MANIFEST
        status = _UPDATE_STATE.get('status')
    if status == 'applying':
        return {'ok': True, 'already_applying': True, 'update': update_status_payload()}
    if manifest is None:
        checked = check_for_update(manual=True)
        if not checked.get('ok'):
            return checked
        with _UPDATE_LOCK:
            manifest = _UPDATE_MANIFEST
    info = _updater.check_update(read_version(), manifest)
    if not info['needs_update']:
        _set_update_state(status='up_to_date')
        return {'ok': True, 'up_to_date': True, 'update': update_status_payload()}
    if info['needs_exe_update']:
        _set_update_state(status='available', needs_exe_update=True, can_hot_update=False)
        return {
            'ok': False,
            'error': '此版本需要更新程序本体（EXE），请下载新版安装包后覆盖安装。',
            'needs_exe_update': True,
            'exe': manifest.get('exe'),
            'update': update_status_payload(),
        }
    if has_running_tasks():
        _save_pending_manifest(manifest)
        _set_update_state(status='deferred', pending_apply=True)
        threading.Thread(target=_deferred_watcher, daemon=True,
                         name='local-ig-update-watcher').start()
        return {'ok': True, 'deferred': True,
                'message': '有下载/转换任务在运行，任务结束后自动应用更新。',
                'update': update_status_payload()}
    _start_apply_thread(manifest)
    return {'ok': True, 'applying': True, 'update': update_status_payload()}


def rollback_update() -> dict[str, Any]:
    """回滚到上一版（update-record.json 记录的备份目录）。"""
    if _updater is None:
        return {'ok': False, 'error': '更新模块不可用', 'update': update_status_payload()}
    if has_running_tasks():
        return {'ok': False, 'deferred': True,
                'error': '有下载/转换任务在运行，请等任务结束后再回滚。',
                'update': update_status_payload()}
    target = update_target_dir()
    try:
        record = json.loads((target / 'update-record.json').read_text(encoding='utf-8'))
        backup_dir = record['backup_dir']
    except Exception:
        return {'ok': False, 'error': '没有可回滚的更新记录。', 'update': update_status_payload()}
    try:
        result = _updater.rollback(target, backup_dir)
    except Exception as exc:
        _set_update_state(status='error', error=str(exc))
        return {'ok': False, 'error': str(exc), 'update': update_status_payload()}
    _clear_pending_manifest()
    _set_update_state(status='rolled_back', pending_apply=False, error=None,
                      latest_version=None, can_hot_update=False)
    return {'ok': True, 'rolled_back': True, 'result': result,
            'update': update_status_payload()}


def start_auto_update_check() -> None:
    """启动时：先处理上次延迟待应用的更新；否则按开关后台检查（静默）。"""
    if _updater is None:
        return

    def _run() -> None:
        pending = _load_pending_manifest()
        if pending is not None:
            try:
                info = _updater.check_update(read_version(), pending)
            except Exception:
                info = None
            if info and info['can_hot_update']:
                global _UPDATE_MANIFEST
                with _UPDATE_LOCK:
                    _UPDATE_MANIFEST = pending
                if has_running_tasks():
                    _set_update_state(status='deferred', pending_apply=True,
                                      latest_version=info['latest_version'],
                                      notes=info['notes'], can_hot_update=True)
                    threading.Thread(target=_deferred_watcher, daemon=True,
                                     name='local-ig-update-watcher').start()
                else:
                    _start_apply_thread(pending)
                return
            _clear_pending_manifest()
        if load_update_config()['auto_check']:
            check_for_update(manual=False)

    threading.Thread(target=_run, daemon=True, name='local-ig-update-check').start()



# ---------------- 远程模式安全（默认本机行为不变） ----------------

def is_tailscale_ip(value: str) -> bool:
    try:
        return ipaddress.ip_address(value) in TAILSCALE_NET
    except ValueError:
        return False


def detect_tailscale_ip() -> str | None:
    """探测本机 Tailscale IP（100.64.0.0/10）；探测不到返回 None，绝不回退 0.0.0.0。"""
    exe = shutil.which('tailscale')
    if exe:
        try:
            out = subprocess.run([exe, 'ip', '-4'], capture_output=True, text=True, timeout=5)
            for line in out.stdout.splitlines():
                cand = line.strip()
                if is_tailscale_ip(cand):
                    return cand
        except Exception:
            pass
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            cand = info[4][0]
            if is_tailscale_ip(cand):
                return cand
    except OSError:
        pass
    return None


def resolve_host() -> str:
    """决定绑定地址。远程模式只绑 Tailscale IP；显式 LOCAL_IG_HOST 也必须是 Tailscale IP。"""
    global HOST
    if not REMOTE_MODE:
        return HOST
    explicit = os.environ.get('LOCAL_IG_HOST', '').strip()
    if explicit:
        if not is_tailscale_ip(explicit):
            raise SystemExit(f'[错误] 远程模式只允许绑定 Tailscale IP（100.64.0.0/10），拒绝: {explicit}')
        HOST = explicit
        return HOST
    detected = detect_tailscale_ip()
    if not detected:
        raise SystemExit('[错误] 远程模式未探测到 Tailscale IP，请先启动 Tailscale，或用 LOCAL_IG_HOST 指定本机 Tailscale IP。')
    HOST = detected
    return HOST


def load_or_create_remote_token() -> str:
    """远程令牌：环境变量优先；否则存 ~/.local-ig/remote_token（不在静态服务根目录内）。"""
    env_token = os.environ.get('LOCAL_IG_REMOTE_TOKEN', '').strip()
    if env_token:
        return env_token
    token_file = Path.home() / '.local-ig' / 'remote_token'
    try:
        if token_file.exists():
            existing = token_file.read_text(encoding='utf-8').strip()
            if existing:
                return existing
    except OSError:
        pass
    token = secrets.token_urlsafe(32)
    try:
        token_file.parent.mkdir(parents=True, exist_ok=True)
        token_file.write_text(token, encoding='utf-8')
        try:
            token_file.chmod(0o600)
        except OSError:
            pass
    except OSError:
        pass
    return token


_SENSITIVE_NAMES = {'xhs_cookie.txt', 'remote_token', '.env', '.local-ig-index.json'}
_SENSITIVE_SUFFIXES = ('.log', '.cookie', '.session')


def is_sensitive_static_path(url_path: str) -> bool:
    """静态服务禁读：cookie/session/日志/.git/配置等。"""
    decoded = urllib.parse.unquote(url_path).split('?', 1)[0].replace('\\', '/')
    parts = [p for p in decoded.split('/') if p not in ('', '.')]
    if any(p == '..' for p in parts):
        return True
    if '.git' in parts or '.local-ig' in parts:
        return True
    if not parts:
        return False
    name = parts[-1].lower()
    if name in _SENSITIVE_NAMES:
        return True
    if name.endswith(_SENSITIVE_SUFFIXES):
        return True
    if 'cookie' in name or 'sessionid' in name:
        return True
    return False


def allowed_roots() -> list[Path]:
    roots = [resolve_launch_dir(), ROOT, resolve_launch_dir() / LOCAL_IG_BOOTSTRAP_DIR]
    extra = os.environ.get('LOCAL_IG_ALLOWED_ROOTS', '').strip()
    if extra:
        roots.extend(Path(p).expanduser() for p in extra.split(os.pathsep) if p.strip())
    resolved: list[Path] = []
    for r in roots:
        try:
            resolved.append(r.resolve())
        except OSError:
            pass
    return resolved


def path_within_allowed_roots(value: str) -> bool:
    """远程模式路径校验：目标必须落在允许根目录内（resolve 后前缀校验，防穿越）。"""
    if not REMOTE_MODE:
        return True
    try:
        target = Path(value).expanduser().resolve()
    except (OSError, RuntimeError):
        return False
    return any(target == root or root in target.parents for root in allowed_roots())


def _auth_rate_limited(ip: str) -> bool:
    now = time.time()
    hits = [t for t in _AUTH_FAILURES.get(ip, []) if now - t < 60]
    _AUTH_FAILURES[ip] = hits
    return len(hits) >= 10


class QuietHandler(SimpleHTTPRequestHandler):
    def log_message(self, format: str, *args) -> None:
        if REMOTE_MODE:
            print(f"[远程访问] {time.strftime('%Y-%m-%d %H:%M:%S')} {self.client_address[0]} {format % args}")

    def list_directory(self, path):  # 关闭目录列表
        self.send_error(403, 'Directory listing disabled')
        return None

    def _request_token(self) -> str:
        header = self.headers.get('X-Local-IG-Token', '').strip()
        if header:
            return header
        cookie = self.headers.get('Cookie', '')
        for part in cookie.split(';'):
            part = part.strip()
            if part.startswith('local_ig_token='):
                return urllib.parse.unquote(part.split('=', 1)[1])
        query = urllib.parse.urlparse(self.path).query
        params = urllib.parse.parse_qs(query)
        if params.get('token'):
            return params['token'][0]
        return ''

    def _authorized(self) -> bool:
        if not REMOTE_MODE:
            return True
        if not REMOTE_TOKEN:
            return False
        return hmac.compare_digest(self._request_token(), REMOTE_TOKEN)

    def _reject_unauthorized(self) -> None:
        ip = self.client_address[0]
        if _auth_rate_limited(ip):
            self._send_json({'ok': False, 'error': 'rate_limited'}, status=429)
            return
        _AUTH_FAILURES.setdefault(ip, []).append(time.time())
        self._send_json({'ok': False, 'error': 'unauthorized'}, status=401)

    def _send_login_page(self) -> None:
        html = (
            '<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width,initial-scale=1">'
            '<title>本地相册 · 远程访问</title></head><body style="font-family:sans-serif;max-width:360px;margin:12vh auto;padding:0 16px">'
            '<h2>本地相册远程访问</h2><p>请输入远程访问令牌（启动窗口或 ~/.local-ig/remote_token）。</p>'
            '<form method="POST" action="/__login__">'
            '<input name="token" type="password" style="width:100%;padding:10px" autocomplete="current-password">'
            '<button style="width:100%;padding:10px;margin-top:10px">进入</button></form></body></html>'
        ).encode('utf-8')
        self.send_response(401)
        self.send_header('Content-Type', 'text/html; charset=utf-8')
        self.send_header('Content-Length', str(len(html)))
        self.end_headers()
        self.wfile.write(html)

    def do_GET(self) -> None:
        if is_sensitive_static_path(self.path):
            self.send_error(403, 'Forbidden')
            return
        if not self._authorized():
            self._send_login_page()
            return
        super().do_GET()

    def do_HEAD(self) -> None:
        if is_sensitive_static_path(self.path) or not self._authorized():
            self.send_error(403, 'Forbidden')
            return
        super().do_HEAD()

    def end_headers(self) -> None:
        # Avoid stale frontend JS/HTML from browser cache during frequent local updates.
        self.send_header('Cache-Control', 'no-store, no-cache, must-revalidate, max-age=0')
        self.send_header('Pragma', 'no-cache')
        self.send_header('Expires', '0')
        super().end_headers()

    def _send_json(self, data: dict[str, Any], status: int = 200) -> None:
        payload = json.dumps(data, ensure_ascii=False).encode('utf-8')
        self.send_response(status)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_POST(self) -> None:
        if self.path == '/__login__':
            length = int(self.headers.get('Content-Length', '0'))
            raw = self.rfile.read(length).decode('utf-8', errors='ignore') if length else ''
            token = urllib.parse.parse_qs(raw).get('token', [''])[0]
            if REMOTE_MODE and REMOTE_TOKEN and hmac.compare_digest(token, REMOTE_TOKEN):
                self.send_response(302)
                self.send_header('Location', '/local-ig.html')
                self.send_header('Set-Cookie', f'local_ig_token={urllib.parse.quote(token)}; HttpOnly; SameSite=Strict; Path=/')
                self.send_header('Content-Length', '0')
                self.end_headers()
            else:
                self._reject_unauthorized()
            return
        if self.path not in ('/__open_folder__', '/__run_ig_download__', '/__ig_download_status__', '/__run_add_task__', '/__get_server_info__', '/__video_screenshot__', '/__video_clip__', '/__update_status__', '/__check_update__', '/__apply_update__', '/__rollback_update__', '/__set_auto_update__'):
            self._send_json({'ok': False, 'error': 'not_found'}, status=404)
            return
        if not self._authorized():
            self._reject_unauthorized()
            return
        try:
            length = int(self.headers.get('Content-Length', '0'))
            raw = self.rfile.read(length).decode('utf-8') if length else '{}'
            data = json.loads(raw)
            if self.path == '/__open_folder__':
                path = str(data.get('path') or '').strip()
                result = open_folder_in_explorer(path)
            elif self.path == '/__get_server_info__':
                result = {'ok': True, 'root': str(resolve_launch_dir()), 'bootstrap_dir': LOCAL_IG_BOOTSTRAP_DIR, 'version': read_version(), 'remote': REMOTE_MODE, 'update': update_status_payload()}
            elif self.path == '/__update_status__':
                result = {'ok': True, 'update': update_status_payload()}
            elif self.path == '/__check_update__':
                result = check_for_update(manual=True)
            elif self.path == '/__apply_update__':
                result = apply_update()
            elif self.path == '/__rollback_update__':
                result = rollback_update()
            elif self.path == '/__set_auto_update__':
                result = set_auto_update(bool(data.get('enabled')))
            elif self.path == '/__ig_download_status__':
                pid = int(data.get('pid') or 0)
                result = get_ig_download_status(pid)
            elif self.path == '/__run_add_task__':
                result = run_add_task(data)
            elif self.path == '/__video_screenshot__':
                result = run_video_screenshot(data)
            elif self.path == '/__video_clip__':
                result = run_video_clip(data)
            else:
                result = run_ig_download(data)
            self._send_json(result, status=200 if result.get('ok') else 400)
        except Exception as exc:
            self._send_json({'ok': False, 'error': str(exc)}, status=500)


def run_video_screenshot(payload: dict[str, Any]) -> dict[str, Any]:
    video_path_str = str(payload.get('path') or '').strip()
    time_offset = str(payload.get('time') or '').strip()

    if not video_path_str:
        return {'ok': False, 'error': '视频路径不能为空'}
    if not time_offset:
        return {'ok': False, 'error': '截图时间不能为空'}

    try:
        video_path = Path(video_path_str)
    except Exception:
        return {'ok': False, 'error': '无效的视频路径'}

    if not video_path.exists() or not video_path.is_file():
        return {'ok': False, 'error': f'未找到视频文件: {video_path_str}'}
    if not path_within_allowed_roots(video_path_str):
        return {'ok': False, 'error': 'path_outside_allowed_roots'}

    # 1. 查找 ffmpeg 可执行文件
    ffmpeg_cmd = None

    # 1.1 查找打包环境释放目录中的 ffmpeg.exe
    if getattr(sys, 'frozen', False):
        mei = getattr(sys, '_MEIPASS', None)
        if mei:
            bundled = Path(mei) / 'ffmpeg.exe'
            if bundled.exists():
                ffmpeg_cmd = str(bundled)

    # 1.2 查找当前执行目录或视频同级目录下是否有 ffmpeg.exe
    if not ffmpeg_cmd:
        candidates = [
            resolve_launch_dir() / 'ffmpeg.exe',
            video_path.parent / 'ffmpeg.exe',
            ROOT / 'ffmpeg.exe'
        ]
        for candidate in candidates:
            if candidate.exists() and candidate.is_file():
                ffmpeg_cmd = str(candidate)
                break

    # 1.3 查找系统环境变量中的 ffmpeg
    if not ffmpeg_cmd:
        sys_ffmpeg = shutil.which('ffmpeg')
        if sys_ffmpeg:
            ffmpeg_cmd = sys_ffmpeg

    if not ffmpeg_cmd:
        return {
            'ok': False,
            'error': '未在安装包或系统中检测到 ffmpeg。请确保系统已安装 ffmpeg 并配置到环境变量中。'
        }

    # 2. 生成截图文件名与目标路径
    cleaned_time = time_offset.replace(':', '_').replace('/', '_').replace('\\', '_').replace('*', '_').replace('?', '_').replace('"', '_').replace('<', '_').replace('>', '_').replace('|', '_')
    video_dir = video_path.parent
    video_stem = video_path.stem
    output_filename = f"{video_stem}_shot_{cleaned_time}.png"
    output_path = video_dir / output_filename

    # 3. 组装 FFmpeg 命令并执行
    cmd = [
        ffmpeg_cmd,
        '-y',
        '-ss', time_offset,
        '-i', str(video_path),
        '-frames:v', '1',
        '-pix_fmt', 'rgb24',
        str(output_path)
    ]

    creationflags = getattr(subprocess, 'CREATE_NO_WINDOW', 0)
    startupinfo = None
    if hasattr(subprocess, 'STARTUPINFO'):
        startupinfo = subprocess.STARTUPINFO()
        startupinfo.dwFlags |= getattr(subprocess, 'STARTF_USESHOWWINDOW', 0)

    try:
        proc = subprocess.run(
            cmd,
            creationflags=creationflags,
            startupinfo=startupinfo,
            capture_output=True,
            text=True,
            encoding='utf-8',
            errors='ignore',
            timeout=15
        )
        if proc.returncode == 0:
            return {'ok': True, 'filename': output_filename, 'path': str(output_path)}
        else:
            err_msg = proc.stderr or proc.stdout or '未知错误'
            return {'ok': False, 'error': f'FFmpeg 截图失败: {err_msg.strip()}'}
    except subprocess.TimeoutExpired:
        return {'ok': False, 'error': 'FFmpeg 截图执行超时'}
    except Exception as e:
        return {'ok': False, 'error': f'截图过程发生异常: {str(e)}'}


def run_video_clip(payload: dict[str, Any]) -> dict[str, Any]:
    video_path_str = str(payload.get('path') or '').strip()
    start_time = str(payload.get('start') or '').strip()
    end_time = str(payload.get('end') or '').strip()
    reencode = bool(payload.get('reencode'))

    if not video_path_str:
        return {'ok': False, 'error': '视频路径不能为空'}
    if not start_time or not end_time:
        return {'ok': False, 'error': '开始时间与结束时间不能为空'}

    try:
        video_path = Path(video_path_str)
    except Exception:
        return {'ok': False, 'error': '无效的视频路径'}

    if not video_path.exists() or not video_path.is_file():
        return {'ok': False, 'error': f'未找到视频文件: {video_path_str}'}
    if not path_within_allowed_roots(video_path_str):
        return {'ok': False, 'error': 'path_outside_allowed_roots'}

    # 1. 查找 ffmpeg 可执行文件
    ffmpeg_cmd = None

    # 1.1 查找打包环境释放目录中的 ffmpeg.exe
    if getattr(sys, 'frozen', False):
        mei = getattr(sys, '_MEIPASS', None)
        if mei:
            bundled = Path(mei) / 'ffmpeg.exe'
            if bundled.exists():
                ffmpeg_cmd = str(bundled)

    # 1.2 查找当前执行目录或视频同级目录下是否有 ffmpeg.exe
    if not ffmpeg_cmd:
        candidates = [
            resolve_launch_dir() / 'ffmpeg.exe',
            video_path.parent / 'ffmpeg.exe',
            ROOT / 'ffmpeg.exe'
        ]
        for candidate in candidates:
            if candidate.exists() and candidate.is_file():
                ffmpeg_cmd = str(candidate)
                break

    # 1.3 查找系统环境变量中的 ffmpeg
    if not ffmpeg_cmd:
        sys_ffmpeg = shutil.which('ffmpeg')
        if sys_ffmpeg:
            ffmpeg_cmd = sys_ffmpeg

    if not ffmpeg_cmd:
        return {
            'ok': False,
            'error': '未在安装包或系统中检测到 ffmpeg。'
        }

    # 2. 生成合法的裁剪短视频文件名与目标路径
    cleaned_start = start_time.replace(':', '_').replace('.', '_')
    cleaned_end = end_time.replace(':', '_').replace('.', '_')
    video_dir = video_path.parent
    video_stem = video_path.stem
    output_filename = f"{video_stem}_clip_{cleaned_start}_to_{cleaned_end}.mp4"
    output_path = video_dir / output_filename

    # 3. 组装 FFmpeg 命令并执行
    if not reencode:
        cmd = [
            ffmpeg_cmd,
            '-y',
            '-ss', start_time,
            '-to', end_time,
            '-i', str(video_path),
            '-c', 'copy',
            str(output_path)
        ]
    else:
        cmd = [
            ffmpeg_cmd,
            '-y',
            '-ss', start_time,
            '-to', end_time,
            '-i', str(video_path),
            '-c:v', 'libx264',
            '-preset', 'superfast',
            '-crf', '22',
            '-c:a', 'aac',
            str(output_path)
        ]

    creationflags = getattr(subprocess, 'CREATE_NO_WINDOW', 0)
    startupinfo = None
    if hasattr(subprocess, 'STARTUPINFO'):
        startupinfo = subprocess.STARTUPINFO()
        startupinfo.dwFlags |= getattr(subprocess, 'STARTF_USESHOWWINDOW', 0)

    try:
        proc = subprocess.run(
            cmd,
            creationflags=creationflags,
            startupinfo=startupinfo,
            capture_output=True,
            text=True,
            encoding='utf-8',
            errors='ignore',
            timeout=35
        )
        if proc.returncode == 0:
            return {'ok': True, 'filename': output_filename, 'path': str(output_path)}
        else:
            err_msg = proc.stderr or proc.stdout or '未知错误'
            return {'ok': False, 'error': f'FFmpeg 裁剪失败: {err_msg.strip()}'}
    except subprocess.TimeoutExpired:
        return {'ok': False, 'error': 'FFmpeg 裁剪执行超时'}
    except Exception as e:
        return {'ok': False, 'error': f'裁剪过程发生异常: {str(e)}'}


def make_url(port: int) -> str:
    return f'http://{HOST}:{port}/local-ig.html'


def write_status(state: str, **extra: Any) -> None:
    if not STATUS_FILE:
        return
    payload = {'state': state, **extra}
    try:
        Path(STATUS_FILE).write_text(json.dumps(payload, ensure_ascii=False), encoding='utf-8')
    except Exception:
        pass


def is_port_free(host: str, port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        try:
            sock.bind((host, port))
        except OSError:
            return False
    return True


def acquire_instance_lock() -> bool:
    """
    通过绑定专用本地端口（INSTANCE_LOCK_PORT）实现多进程锁。
    防止用户重复双击启动多个后台服务实例导致端口冲突或文件句柄争抢。
    """
    global INSTANCE_LOCK_SOCKET
    lock_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        lock_sock.bind((HOST, INSTANCE_LOCK_PORT))
        lock_sock.listen(1)
    except OSError:
        try:
            lock_sock.close()
        except Exception:
            pass
        return False
    INSTANCE_LOCK_SOCKET = lock_sock
    return True


def open_existing_server_page() -> bool:
    """
    如果检测到后台服务已健康运行，直接在系统默认浏览器中打开已有网页，防止重复启动。
    """
    url = make_url(DEFAULT_PORT)
    if not is_server_healthy(url):
        return False
    try:
        webbrowser.open(url)
        return True
    except Exception:
        return False


def is_server_healthy(url: str) -> bool:
    """
    通过发起轻量级 HTTP GET 请求，检测特定服务页面是否正常响应（包含相册特征标志符），判断服务健康状态。
    """
    try:
        with urllib.request.urlopen(url, timeout=1.5) as resp:
            if resp.status != 200:
                return False
            content = resp.read(4096).decode('utf-8', errors='ignore')
            return 'btnWelcomeOpen' in content or '<!DOCTYPE html' in content
    except (OSError, urllib.error.URLError, TimeoutError):
        return False


def find_available_port(start_port: int, attempts: int = 30) -> int:
    """
    自适应端口查找：如果默认端口被占用，在指定尝试次数内自动递增寻找可用端口。
    """
    for port in range(start_port, start_port + attempts):
        if is_port_free(HOST, port):
            return port
    raise OSError(f'找不到可用端口（已尝试 {start_port} ~ {start_port + attempts - 1}）')


def open_folder_in_explorer(path: str) -> dict[str, Any]:
    """
    在 Windows 资源管理器中打开指定目录（安全拼接校准后的绝对路径）。
    """
    if not path:
        return {'ok': False, 'error': 'empty_path'}
    if not path_within_allowed_roots(path):
        return {'ok': False, 'error': 'path_outside_allowed_roots', 'path': path}
    try:
        target = Path(path)
    except Exception:
        return {'ok': False, 'error': 'invalid_path'}
    if not target.exists():
        return {'ok': False, 'error': 'not_found', 'path': path}
    try:
        if sys.platform == 'win32':
            # 调用 explorer.exe 打开选定的文件夹
            subprocess.Popen(['explorer.exe', str(target)])
        elif sys.platform == 'darwin':
            subprocess.Popen(['open', str(target)])
        else:
            opener = shutil.which('xdg-open')
            if not opener:
                return {'ok': False, 'error': 'no_file_manager_opener', 'path': str(target)}
            subprocess.Popen([opener, str(target)])
        return {'ok': True, 'path': str(target)}
    except Exception as exc:
        return {'ok': False, 'error': str(exc), 'path': str(target)}


def _resolve_python_cmd() -> list[str] | None:
    """
    解析系统可用的 Python 解释器执行路径（以 `-u` 无缓冲模式运行）。
    打包后 exe 并非标准的 python 解释器本身，故在 fallback 脚本模式时优先从系统 PATH 中搜寻。
    """
    py = shutil.which('python')
    if py:
        return [py, '-u']
    py_launcher = shutil.which('py')
    if py_launcher:
        return [py_launcher, '-3', '-u']
    return None


def get_clean_env() -> dict[str, str]:
    """获取清除 PyInstaller 隔离干扰后的干净环境变量，供系统 Python 子进程使用"""
    env = os.environ.copy()
    for var in ["PYTHONPATH", "PYTHONHOME", "PYTHONNOUSERSITE"]:
        env.pop(var, None)
    mei = getattr(sys, '_MEIPASS', None)
    if mei and "PATH" in env:
        paths = env["PATH"].split(os.pathsep)
        cleaned_paths = [p for p in paths if mei.lower() not in p.lower()]
        env["PATH"] = os.pathsep.join(cleaned_paths)
    return env


def _resolve_script(name: str) -> Path | None:
    """
    通用脚本路径定位器，用于查找依赖的翻译、转换或下载 Python 源码文件。
    优先查找磁盘上的物理文件，避开 PyInstaller 的临时解压目录（_MEIPASS），防止 DLL 冲突。
    """
    launch_dir = resolve_launch_dir()
    candidates = [
        launch_dir / LOCAL_IG_BOOTSTRAP_DIR / name,
        launch_dir / name,
        Path.cwd() / name,
        ROOT / name,
    ]
    mei = getattr(sys, '_MEIPASS', None)
    for path in candidates:
        if mei and mei in str(path):
            continue
        if path.exists() and path.is_file():
            return path
    for path in candidates:
        if path.exists() and path.is_file():
            return path
    return None


def _resolve_ig_script() -> Path | None:
    """
    寻找本地下载脚本 ig_download.py 的具体物理路径（兼容源码运行与解压后运行）。
    """
    return _resolve_script('ig_download.py')


def _resolve_binary_or_script(name: str) -> tuple[list[str], Path] | None:
    """
    自适应可执行命令解析：
    1. 打包模式（frozen）：优先加载打包进去的同名二进制 EXE 进程组件（如 ig_download.exe）。
    2. 开发源码模式：自动退回使用系统 Python 运行对应的 .py 脚本。
    """
    # 1) 打包环境下，优先使用同目录（临时解压路径 ROOT）下的预编译二进制 EXE 文件
    if getattr(sys, 'frozen', False):
        exe_name = name.replace('.py', '.exe')
        exe_path = ROOT / exe_name
        if exe_path.exists():
            return [str(exe_path)], ROOT

    # 2) 非打包模式下，回退为 Python 解释器 + 脚本形式运行
    script = _resolve_script(name)
    py_cmd = _resolve_python_cmd()
    if script and py_cmd:
        return [*py_cmd, str(script)], script.parent

    return None



def run_python_script_in_process(script_name: str, args: list[str], log_path: Path) -> None:
    """
    在 multiprocessing.Process 子进程中执行对应的 Python 脚本。
    """
    import sys
    import time
    import importlib
    
    script_dir = Path(__file__).resolve().parent
    if str(script_dir) not in sys.path:
        sys.path.insert(0, str(script_dir))
    mei = getattr(sys, '_MEIPASS', None)
    if mei and str(mei) not in sys.path:
        sys.path.insert(0, str(mei))
        
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with open(log_path, 'a', encoding='utf-8', errors='ignore') as logf:
        logf.write(f'\n=== launch process {time.strftime("%Y-%m-%d %H:%M:%S")} ===\n')
        logf.write(f'script: {script_name} {" ".join(args)}\n')
        logf.flush()
        
        # 重定向 stdio 进日志文件
        sys.stdout = logf
        sys.stderr = logf
        
        sys.argv = [script_name] + args
        
        try:
            module_name = script_name.replace('.py', '')
            mod = importlib.import_module(module_name)
            
            exit_code = 0
            if hasattr(mod, 'main'):
                res = mod.main()
                if isinstance(res, int):
                    exit_code = res
            sys.exit(exit_code)
        except SystemExit as se:
            sys.exit(se.code)
        except Exception as exc:
            import traceback
            traceback.print_exc(file=logf)
            sys.exit(1)


def _start_background_process_task(script_name: str, args: list[str], log_path: Path) -> dict[str, Any]:
    script_path = _resolve_script(script_name)
    if not script_path:
        return {'ok': False, 'error': f'script_not_found: {script_name}'}

    py_cmd = _resolve_python_cmd()
    if not py_cmd:
        py_cmd = [get_python_executable(), '-u']

    log_path.parent.mkdir(parents=True, exist_ok=True)
    logf = open(log_path, 'a', encoding='utf-8', errors='ignore')
    logf.write(f'\n=== launch process {time.strftime("%Y-%m-%d %H:%M:%S")} ===\n')
    logf.write(f'script: {script_name} {" ".join(args)}\n')
    logf.flush()

    try:
        p = subprocess.Popen(
            py_cmd + [str(script_path)] + args,
            stdout=logf,
            stderr=logf,
            env=get_clean_env(),
            creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == 'win32' else 0
        )
        IG_TASKS[p.pid] = {
            'proc': p,
            'log': str(log_path),
            'log_file': logf
        }
        return {'ok': True, 'pid': p.pid, 'cmd': [script_name] + args, 'log': str(log_path)}
    except Exception as e:
        logf.write(f'Failed to start process: {e}\n')
        logf.close()
        return {'ok': False, 'error': f'start_failed: {e}'}


def run_add_task(payload: dict[str, Any]) -> dict[str, Any]:
    platform = str(payload.get('platform') or '').strip().lower()
    launch_dir = resolve_launch_dir()
    for _key in ('output', 'path'):
        _val = str(payload.get(_key) or '').strip()
        if _val:
            _abs = _val if Path(_val).is_absolute() else str((launch_dir / _val).resolve())
            if not path_within_allowed_roots(_abs):
                return {'ok': False, 'error': 'path_outside_allowed_roots'}

    try:
        if platform == 'xhs':
            user = str(payload.get('user') or '').strip()
            output = str(payload.get('output') or '').strip()
            count = int(payload.get('count') or 0)
            cookie = str(payload.get('cookie') or '').strip()
            if not user:
                return {'ok': False, 'error': 'missing_user'}
            if not output:
                return {'ok': False, 'error': 'missing_output'}
            out_path = Path(output)
            if not out_path.is_absolute():
                out_path = (launch_dir / out_path).resolve()
            out_path.mkdir(parents=True, exist_ok=True)
            
            script_name = 'xhs_download.py'
            script = _resolve_script(script_name)
            if script is None:
                return {'ok': False, 'error': 'xhs_downloader_not_found'}
            
            args = [user, '--output', str(out_path)]
            if count > 0:
                args.extend(['--count', str(count)])
            if cookie:
                args.extend(['--cookie', cookie])
                
            log_path = out_path / f'xhs_download_{int(time.time())}.log'
            return _start_background_process_task(script_name, args, log_path)

        if platform in ('flat', 'hhcat'):
            folder = str(payload.get('path') or '').strip()
            dry_run = bool(payload.get('dry_run'))
            if not folder:
                return {'ok': False, 'error': 'missing_path'}
            target = Path(folder)
            if not target.is_absolute():
                target = (launch_dir / target).resolve()
            if not target.exists() or not target.is_dir():
                return {'ok': False, 'error': 'path_not_found', 'path': str(target)}
            script_name = 'flat_convert.py' if platform == 'flat' else 'hhcat_convert.py'
            script = _resolve_script(script_name)
            if script is None:
                return {'ok': False, 'error': f'{platform}_converter_not_found'}
            
            args = [str(target)]
            if dry_run:
                args.append('--dry-run')
                
            log_path = target / f'{platform}_convert_{int(time.time())}.log'
            return _start_background_process_task(script_name, args, log_path)

        if platform == 'trans':
            folder = str(payload.get('path') or '').strip()
            lang = str(payload.get('lang') or 'en').strip() or 'en'
            script_name = 'APP - deep-translator.py'
            script = _resolve_script(script_name)
            if script is None:
                return {'ok': False, 'error': 'translator_not_found'}
                
            args = ['--lang', lang]
            log_dir = resolve_launch_dir()
            if folder:
                target = Path(folder)
                if not target.is_absolute():
                    target = (launch_dir / target).resolve()
                if not target.exists() or not target.is_dir():
                    return {'ok': False, 'error': 'path_not_found', 'path': str(target)}
                args.extend(['--folder', str(target)])
                log_dir = target
            log_path = log_dir / f'translate_{int(time.time())}.log'
            return _start_background_process_task(script_name, args, log_path)

        return {'ok': False, 'error': 'unsupported_platform'}
    except Exception as exc:
        return {'ok': False, 'error': f'start_failed: {exc}'}


def run_ig_download(payload: dict[str, Any]) -> dict[str, Any]:
    username = str(payload.get('username') or '').strip().lstrip('@')
    output = str(payload.get('output') or '').strip()
    sessionid = str(payload.get('sessionid') or '').strip()
    count = int(payload.get('count') or 0)
    use_cookies = bool(payload.get('use_cookies_from_browser'))

    if not username:
        return {'ok': False, 'error': 'missing_username'}
    if not output:
        return {'ok': False, 'error': 'missing_output'}
    _abs_output = output if Path(output).is_absolute() else str((resolve_launch_dir() / output).resolve())
    if not path_within_allowed_roots(_abs_output):
        return {'ok': False, 'error': 'path_outside_allowed_roots'}

    out_path = Path(output)
    if not out_path.is_absolute():
        out_path = (resolve_launch_dir() / out_path).resolve()
    if out_path.exists() and out_path.is_file():
        return {'ok': False, 'error': 'output_is_file', 'output': str(out_path)}
    try:
        out_path.mkdir(parents=True, exist_ok=True)
    except Exception as exc:
        return {'ok': False, 'error': f'cannot_create_output: {exc}'}

    try:
        profile_dir = out_path / username
        profile_dir.mkdir(parents=True, exist_ok=True)
        role1_candidates = [
            out_path / '角色1',
            out_path.parent / '角色1',
            resolve_launch_dir() / '角色1',
        ]
        role1_dir = next((p for p in role1_candidates if p.exists() and p.is_dir()), None)
        if role1_dir is not None:
            import _common
            for child in role1_dir.iterdir():
                if child.is_dir():
                    parts = child.name.split('-')
                    first_part_clean = _common.clean_emoji_and_trim(parts[0].strip())
                    if first_part_clean in _common.VALID_CORES:
                        (profile_dir / child.name).mkdir(parents=True, exist_ok=True)
    except Exception:
        pass

    script_name = 'ig_download.py'
    script = _resolve_script(script_name)
    if script is None:
        return {'ok': False, 'error': 'ig_downloader_not_found'}

    args = [username, '--output', str(out_path)]
    if count > 0:
        args.extend(['--count', str(count)])
    if sessionid:
        args.extend(['--sessionid', sessionid])
    elif use_cookies:
        args.extend(['--cookies-from-browser', 'chrome'])

    try:
        log_path = out_path / f'ig_download_{username}.log'
        started = _start_background_process_task(script_name, args, log_path)
        if not started.get('ok'):
            return started
        proc = IG_TASKS[int(started['pid'])]['proc']
        time.sleep(0.8)
        
        # 兼容 Popen 的退出检测
        if proc.poll() is not None:
            tail = ''
            try:
                text = log_path.read_text(encoding='utf-8', errors='ignore')
                tail = '\n'.join(text.splitlines()[-6:]).strip()
            except Exception:
                pass
            msg = f'ig_process_exited_immediately(code={proc.returncode})'
            if tail:
                msg = f'{msg}: {tail}'
            if IG_TASKS[int(started['pid'])].get('log_file'):
                try:
                    IG_TASKS[int(started['pid'])]['log_file'].close()
                except Exception:
                    pass
            return {'ok': False, 'error': msg, 'cmd': args, 'log': str(log_path)}
            
        return {
            'ok': True,
            'pid': int(started['pid']),
            'cmd': args,
            'script': script_name,
            'log': str(log_path),
        }
    except Exception as exc:
        return {'ok': False, 'error': f'start_failed: {exc}', 'cmd': args}


def get_ig_download_status(pid: int) -> dict[str, Any]:
    task = IG_TASKS.get(pid)
    if not task:
        return {'ok': False, 'error': 'pid_not_found', 'pid': pid}
    proc = task['proc']
    log_path = Path(task['log'])
    
    # 兼容 Popen 的状态检测
    running = proc.poll() is None
    exit_code = proc.returncode if not running else None

    # 结束时释放句柄
    if not running and task.get('log_file'):
        try:
            task['log_file'].close()
            task['log_file'] = None
        except Exception:
            pass
    
    tail = ''
    try:
        if log_path.exists():
            with open(log_path, 'r', encoding='utf-8', errors='ignore') as f:
                tail = '\n'.join(f.read().splitlines()[-20:])
    except Exception:
        tail = ''
    return {
        'ok': True,
        'pid': pid,
        'running': running,
        'exit_code': exit_code,
        'log': str(log_path),
        'tail': tail,
    }


def get_python_executable() -> str:
    """获取可用的系统 Python 解释器路径，打包模式下在系统 PATH 中寻找 python"""
    if not getattr(sys, 'frozen', False):
        return sys.executable
    import shutil
    for cmd in ["py", "python", "python3"]:
        path = shutil.which(cmd)
        if path:
            return path
    return "python"


def _confirm_side_effect(prompt: str) -> bool:
    """首跑副作用（装依赖/下载内核）先确认；LOCAL_IG_AUTO_INSTALL=1 可跳过确认。"""
    if os.environ.get('LOCAL_IG_AUTO_INSTALL', '').strip() == '1':
        return True
    if not sys.stdin.isatty():
        print(f'[提示] {prompt}（非交互环境已跳过；设置 LOCAL_IG_AUTO_INSTALL=1 可自动执行）')
        return False
    try:
        answer = input(f'{prompt} 是否继续？[y/N] ').strip().lower()
    except EOFError:
        return False
    return answer in ('y', 'yes')


def check_and_install_dependencies():
    """检测缺失依赖；经用户确认后才安装（不再无条件自动 pip install）。"""
    required = {
        "requests": "requests",
        "instaloader": "instaloader",
        "browser_cookie3": "browser-cookie3",
        "deep_translator": "deep-translator",
        "playwright": "playwright",
    }
    missing = []
    for pkg_name, pip_name in required.items():
        try:
            __import__(pkg_name)
        except ImportError:
            missing.append(pip_name)
    if missing:
        print(f"检测到未安装的包: {', '.join(missing)}")
        if not _confirm_side_effect(f"需要安装缺失依赖包: {', '.join(missing)}。"):
            print(f"[提示] 已跳过安装。相关下载功能不可用；可手动运行: pip install {' '.join(missing)}")
            return
        print("====== 正在安装缺失的依赖包 ======")
        print("这通常只需要在第一次运行或升级版本后执行一次，请耐心等待...")
        try:
            py_exe = get_python_executable()
            cmd = [py_exe, "-m", "pip", "install"] + missing
            print(f"执行命令: {' '.join(cmd)}")
            subprocess.run(cmd, check=True)
            print("[OK] 依赖包安装成功！")
        except Exception as e:
            print(f"[错误] 自动安装依赖包失败: {e}")
            print(f"请尝试手动在终端运行: pip install {' '.join(missing)}")
            return

    # 特殊处理 playwright 浏览器内核
    try:
        import playwright
        flag_file = Path.home() / '.local-ig' / '.playwright_installed'
        if 'playwright' in missing or not flag_file.exists():
            if not _confirm_side_effect("需要下载 Playwright Chromium 浏览器内核（用于小红书下载，约一两分钟）。"):
                print("[提示] 已跳过 Chromium 下载，小红书下载功能暂不可用。")
                return
            print("====== 正在初始化 Playwright 浏览器内核 (用于小红书下载) ======")
            print("正在下载 Chromium 内核，这可能需要一两分钟，请耐心等待...")
            flag_file.parent.mkdir(parents=True, exist_ok=True)
            py_exe = get_python_executable()
            cmd = [py_exe, "-m", "playwright", "install", "chromium"]
            subprocess.run(cmd, check=True)
            flag_file.touch()
            print("[OK] Playwright 浏览器内核初始化成功！")
    except Exception as e:
        print(f"[警告] 初始化 Playwright 失败 (将影响小红书下载功能): {e}")


def cleanup_illegal_empty_folders(launch_dir: Path):
    """
    自动清理用户角色目录（如 jovy_irwin）下因历史 BUG 残留的非法物理空外壳文件夹
    （如 📸 角度、😍 愛好、🇲🇾 馬來西亞、备忘-客户）
    """
    import shutil
    import _common

    bootstrap_dir = launch_dir
    if launch_dir.name != LOCAL_IG_BOOTSTRAP_DIR:
        bootstrap_dir = launch_dir / LOCAL_IG_BOOTSTRAP_DIR
        
    if not bootstrap_dir.exists():
        return
        
    try:
        for role_dir in bootstrap_dir.iterdir():
            if not role_dir.is_dir() or role_dir.name in (LOCAL_IG_ROLE_DIRS + ['assets', 'build', 'dist', 'docs', 'release', 'tests', 'scripts', '_common']):
                continue
            
            for child in role_dir.iterdir():
                if not child.is_dir():
                    continue
                
                parts = child.name.split('-')
                first_part_clean = _common.clean_emoji_and_trim(parts[0].strip())
                
                if first_part_clean not in _common.VALID_CORES:
                    has_real_data = False
                    for root, dirs, files in os.walk(child):
                        for file in files:
                            ext = Path(file).suffix.lower()
                            if ext in ('.jpg', '.jpeg', '.png', '.webp', '.mp4', '.mov') or file in ('meta.json', 'notes.json'):
                                has_real_data = True
                                break
                        if has_real_data:
                            break
                    
                    if not has_real_data:
                        if os.environ.get('LOCAL_IG_CLEANUP_EMPTY', '').strip() != '1':
                            print(f"[提示] 发现残留非法空文件夹（未删除，设置 LOCAL_IG_CLEANUP_EMPTY=1 后启动可清理）: {role_dir.name}/{child.name}")
                            continue
                        try:
                            shutil.rmtree(child)
                            print(f"[自动清理] 成功清除了残留非法空文件夹外壳: {role_dir.name}/{child.name}")
                        except Exception as e:
                            print(f"[警告] 自动清理遗留文件夹失败 {child.name}: {e}")
    except Exception as exc:
        print(f"[警告] 非法空壳目录清理扫描异常: {exc}")


def main() -> int:
    global REMOTE_TOKEN
    multiprocessing.freeze_support()
    # 0. 远程模式：先定绑定地址（只绑 Tailscale IP）与令牌，失败直接退出
    if REMOTE_MODE:
        resolve_host()
        REMOTE_TOKEN = load_or_create_remote_token()
        print(f'[远程模式] 将绑定 {HOST}，访问令牌: {REMOTE_TOKEN}')
        print('[远程模式] 手机/其他设备打开页面后输入令牌进入；令牌保存在 ~/.local-ig/remote_token')
    # 0.5 检查依赖（安装前先确认）
    check_and_install_dependencies()
    # 1. 查找当前服务的物理启动目录
    launch_dir = resolve_launch_dir()
    exe_name = Path(sys.executable).name if getattr(sys, 'frozen', False) else ''
    # 安装模式只由显式参数触发。'安装本地IG.exe' 双击 = 生成目录并启动服务，
    # 不再像旧版那样只生成目录就退出（启动链断裂的根源）。
    is_installer_mode = '--install-only' in sys.argv or os.environ.get('LOCAL_IG_INSTALL_ONLY', '').strip() == '1'
    _ = exe_name  # 保留 exe 名识别（'安装本地IG.exe' / 'IG.exe' 均可正常启动）
    
    # 2. 如果是从 "本地IG" 子目录直接启动的，则执行子脚本同步，防止子程序过时
    if launch_dir.name == LOCAL_IG_BOOTSTRAP_DIR:
        sync_runtime_files_to_dir(launch_dir)

    # 3. 如果是从外部启动（即“本地IG”的父级目录），自动在当前路径下初始化并同步标准物理结构
    if launch_dir.name != LOCAL_IG_BOOTSTRAP_DIR:
        try:
            bootstrap_root, role_dirs = ensure_bootstrap_local_ig(launch_dir)
            print(f'[信息] 已确保目录模板: {bootstrap_root}')
            for role_dir in role_dirs:
                print(f'[信息] 已确保角色目录: {role_dir}')
            # 安装器模式：只负责释放物理结构 and 必备脚本，不启动持久运行的 Web 服务器
            if is_installer_mode:
                print('[完成] 安装器模式：仅生成本地IG目录，不自动打开UI。')
                return 0
        except Exception as exc:
            print(f'[警告] 创建模板目录失败: {exc}')

    # 3.5 自动清除历史 BUG 残留下来的空非法分类文件夹
    cleanup_illegal_empty_folders(launch_dir)

    # 4. 加锁，确保同一时间内只有一台后台服务实例在侦听端口
    if not acquire_instance_lock():
        print('[信息] 检测到实例锁已存在，尝试复用已运行页面。')
        if open_existing_server_page():
            return 0
        print('[警告] 发现旧实例但页面不可用，将尝试启动新实例。')

    handler = partial(QuietHandler, directory=str(ROOT))

    # 5. 绑定并检测可用端口，支持自动退让重试
    try:
        port = find_available_port(DEFAULT_PORT, attempts=DEFAULT_PORT_ATTEMPTS)
    except OSError as exc:
        msg = f'[失败] 无法找到可用端口: {exc}'
        print(msg)
        write_status('error', message=msg, requested_port=DEFAULT_PORT)
        return 1

    url = make_url(port)

    # 6. 初始化并运行带线程支持的 HTTP 服务进程
    try:
        httpd = ThreadingHTTPServer((HOST, port), handler)
    except OSError as exc:
        msg = f'[失败] 无法启动服务器: {exc}'
        print(msg)
        print(f'[提示] 请检查端口 {port} 是否被系统策略或其他程序占用')
        write_status('error', message=msg, port=port, url=url)
        return 1

    print('====== 本地相册服务器 ======')
    print(f'目录: {ROOT}')
    if port != DEFAULT_PORT:
        print(f'端口 {DEFAULT_PORT} 已占用，自动改用: {port}')
    print(f'地址: {url}')
    print('按 Ctrl+C 可停止服务')
    write_status('ready', port=port, url=url)

    # 6.5 自动更新：处理上次延迟待应用的更新 / 按开关后台检查（失败静默）
    start_auto_update_check()

    # 7. 自动打开浏览器页面引导用户访问前端 UI
    if not NO_BROWSER:
        try:
            webbrowser.open(url)
        except Exception:
            pass

    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print('\n[停止] 服务器已关闭')
    finally:
        httpd.server_close()
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
