"""生成自动更新清单 update-manifest.json（发布侧工具）。

用法（仓库根目录）::

    python scripts/make_update_manifest.py \
        --base-url https://github.com/TUTAjimha/local-ig-viewer/releases/download/v3.1.0 \
        --notes-file release-notes.md \
        --exe-zip release/LocalAlbum-3.1.0-win64.zip \
        --copy-hot-files release/assets \
        --out release/update-manifest.json

- 版本号读仓库根 ``VERSION``（可用 ``--version`` 覆盖）。
- 热更新文件 = ``updater.ALLOWED_HOT_FILES`` 中仓库里实际存在的文件，
  逐个算 SHA256 与大小，URL = ``<base-url>/<文件名>``。发布时这些文件
  要作为 Release 资产逐个上传（``--copy-hot-files`` 把它们拷到一处方便上传）。
- ``--exe-zip`` 给出时写入 exe 段（文件名/SHA256/URL）；不给时 exe 段为
  null，纯热更新发布。
- 生成后用 ``updater.validate_manifest`` 自校验，校验不过不写文件。
"""

from __future__ import annotations

import argparse
import json
import shutil
import sys
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote

sys.path.insert(0, str(Path(__file__).resolve().parent))
import updater  # noqa: E402


def build_manifest(root: Path, base_url: str, version: str | None = None,
                   notes: str | None = None, min_exe_version: str | None = None,
                   exe_zip: Path | None = None,
                   released_at: str | None = None) -> dict:
    root = Path(root)
    if version is None:
        version = (root / 'VERSION').read_text(encoding='utf-8').strip()
    version = version.strip().lstrip('vV')
    updater.parse_version(version)
    base = base_url.rstrip('/')
    hot_files = []
    for name in sorted(updater.ALLOWED_HOT_FILES):
        path = root / name
        if not path.is_file():
            continue
        hot_files.append({
            'path': name,
            'sha256': updater.sha256_file(path),
            'size': path.stat().st_size,
            'url': f"{base}/{quote(name)}",
        })
    exe = None
    if exe_zip is not None:
        exe_zip = Path(exe_zip)
        if not exe_zip.is_file():
            raise FileNotFoundError(f'exe zip 不存在: {exe_zip}')
        exe = {
            'file': exe_zip.name,
            'sha256': updater.sha256_file(exe_zip),
            'url': f"{base}/{quote(exe_zip.name)}",
        }
    manifest = {
        'version': version,
        'min_exe_version': min_exe_version,
        'released_at': released_at or datetime.now(timezone.utc).strftime('%Y-%m-%d'),
        'notes': notes,
        'hot_files': hot_files,
        'exe': exe,
    }
    # 自校验：URL 必须 https + GitHub 域名、热文件必须在白名单内。
    return updater.validate_manifest(manifest)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description='生成 update-manifest.json')
    parser.add_argument('--root', default=str(Path(__file__).resolve().parents[1]),
                        help='仓库根目录（默认脚本上级目录）')
    parser.add_argument('--base-url', required=True,
                        help='Release 资产下载基地址，如 https://github.com/TUTAjimha/local-ig-viewer/releases/download/v3.1.0')
    parser.add_argument('--version', default=None, help='覆盖 VERSION 文件的版本号')
    parser.add_argument('--notes', default=None, help='更新日志文本')
    parser.add_argument('--notes-file', default=None, help='从文件读更新日志')
    parser.add_argument('--min-exe-version', default=None,
                        help='低于此 exe 版本必须整包更新（默认不限制）')
    parser.add_argument('--exe-zip', default=None, help='EXE 发布 zip 路径（写入 exe 段）')
    parser.add_argument('--copy-hot-files', default=None,
                        help='把热更新文件拷到此目录，便于逐个上传 Release 资产')
    parser.add_argument('--out', default='update-manifest.json', help='输出路径')
    args = parser.parse_args(argv)

    notes = args.notes
    if args.notes_file:
        notes = Path(args.notes_file).read_text(encoding='utf-8').strip()
    manifest = build_manifest(
        Path(args.root), args.base_url, version=args.version, notes=notes,
        min_exe_version=args.min_exe_version,
        exe_zip=Path(args.exe_zip) if args.exe_zip else None,
    )
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding='utf-8')
    print(f"[OK] {out}  version={manifest['version']}  hot_files={len(manifest['hot_files'])}"
          f"  exe={'yes' if manifest['exe'] else 'no'}")
    if args.copy_hot_files:
        dest = Path(args.copy_hot_files)
        dest.mkdir(parents=True, exist_ok=True)
        for entry in manifest['hot_files']:
            shutil.copy2(Path(args.root) / entry['path'], dest / entry['path'])
        print(f"[OK] 热更新文件已拷到 {dest}（发布时逐个上传为 Release 资产）")
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
