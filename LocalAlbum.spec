# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller 打包配置：LocalAlbum 单文件 EXE。

构建方式（在仓库根目录）：
    powershell -ExecutionPolicy Bypass -File scripts/build_release.ps1
或直接：
    python -m PyInstaller --noconfirm --clean LocalAlbum.spec

产物为 dist/LocalAlbum.exe；build_release.ps1 会把它改名为
「安装本地IG.exe」放进 release/LocalAlbum-<VERSION>/ 并打 zip。

设计说明：
- 入口是 scripts/serve_local_album.py（本地 HTTP 服务 + 启动器）。
- local-ig.html 与各下载/转换脚本以 datas 形式打进包，运行时释放到
  临时目录；serve_local_album.py 还支持「外部文件优先」：exe 同级或
  工作目录有同名文件时优先用外部版本，方便热更新、免重新打包。
- ffmpeg 不随包分发（体积大且各平台来源不一）：程序运行时依次在
  打包释放目录、exe 同级目录、系统 PATH 中寻找 ffmpeg，找不到时
  仅视频封面等相关功能受限并给出提示。
- 图标用 assets/local_album_icon.ico。
"""

a = Analysis(
    ['scripts/serve_local_album.py'],
    pathex=[],
    binaries=[],
    datas=[
        ('local-ig.html', '.'),
        ('ig_download.py', '.'),
        ('xhs_download.py', '.'),
        ('flat_convert.py', '.'),
        ('hhcat_convert.py', '.'),
        ('APP - deep-translator.py', '.'),
        ('_common.py', '.'),
        ('VERSION', '.'),
        ('locations_tw.json', '.'),
        ('assets/local_album_icon.ico', 'assets'),
        ('assets/local_album_icon.png', 'assets'),
    ],
    # serve_local_album.py 用到 multiprocessing.freeze_support()，
    # 显式声明避免冻结后子进程入口丢失。
    hiddenimports=['multiprocessing'],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name='LocalAlbum',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    upx_exclude=[],
    runtime_tmpdir=None,
    # 保留控制台窗口：启动日志、端口与错误提示都打在这里，
    # 用户排查问题时能直接看到。
    console=True,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon='assets/local_album_icon.ico',
)
