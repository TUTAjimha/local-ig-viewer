@echo off
chcp 65001 >nul
cd /d "%~dp0"
title 本地相册启动器 (Tailscale 远程版)

echo ========================================================
echo             本地相册启动器 (Tailscale 远程版)
echo ========================================================
echo.
echo [提示] 远程模式只绑定本机 Tailscale IP，不开放局域网/公网。
echo [提示] 其他设备打开页面后需输入访问令牌（本窗口会显示）。
echo [提示] 请先确保 Tailscale 已启动并登录同一账号。
echo.

set LOCAL_IG_REMOTE=1
set LOCAL_IG_NO_BROWSER=1

if exist "安装本地IG.exe" (
    echo 正在启动本地相册服务（exe 版）...
    "安装本地IG.exe" --remote
) else if exist "本地IG\打开本地IG.exe" (
    echo 正在启动本地相册服务（exe 版）...
    "本地IG\打开本地IG.exe" --remote
) else (
    echo 正在启动本地相册服务（Python 版）...
    where py >nul 2>&1
    if not errorlevel 1 (
        py -3 scripts\serve_local_album.py --remote
    ) else (
        python scripts\serve_local_album.py --remote
    )
)

echo.
echo 服务已停止。
pause
