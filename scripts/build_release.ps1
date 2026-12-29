param(
    [string]$Version = ""
)

# 遇到错误即刻停止脚本执行，避免后续脚本继续错跑
$ErrorActionPreference = "Stop"
# 启用严格模式，检查未初始化变量等潜在缺陷
Set-StrictMode -Version Latest

# 获取仓库根目录并切换工作目录，确保所有相对路径起点一致
$repoRoot = Split-Path -Parent $PSScriptRoot
Set-Location $repoRoot

$appName = "LocalAlbum"
$installerExeName = "安装本地IG.exe"
$specFile = "LocalAlbum.spec"

# 1. 验证运行环境依赖
if (-not (Get-Command python -ErrorAction SilentlyContinue)) {
    throw "未找到 Python。请先安装 Python 3 并在系统环境变量 PATH 中配置它。"
}

if (-not (Test-Path $specFile)) {
    throw "找不到 spec 打包配置文件: $specFile"
}

# 2. 自动解析或生成版本号
if ([string]::IsNullOrWhiteSpace($Version)) {
    if (Test-Path "VERSION") {
        $Version = (Get-Content "VERSION" -Raw).Trim()
    }
    if ([string]::IsNullOrWhiteSpace($Version)) {
        # 没有 VERSION 文件时，采用当前日期作为默认版本号
        $Version = (Get-Date -Format "yyyy.MM.dd")
    }
}

Write-Host "[1/4] 清理旧构建目录并关闭运行中的程序实例..."
Stop-Process -Name "LocalAlbum" -ErrorAction SilentlyContinue
Stop-Process -Name "安装本地IG" -ErrorAction SilentlyContinue
Start-Sleep -Seconds 1
Remove-Item -Recurse -Force "build" -ErrorAction SilentlyContinue
Remove-Item -Recurse -Force "dist" -ErrorAction SilentlyContinue
Remove-Item -Recurse -Force "dist_bins" -ErrorAction SilentlyContinue

Write-Host "[2/4] 构建主程序单文件 EXE..."
python -m PyInstaller --noconfirm --clean --distpath dist --workpath build $specFile

$exePath = Join-Path $repoRoot "dist\LocalAlbum.exe"
if (-not (Test-Path $exePath)) {
    throw "构建失败：未找到 $exePath"
}

# 3. 准备生成最终的交付物发布目录
$releaseDir = Join-Path $repoRoot "release\$appName-$Version"
Write-Host "[3/4] 生成发布目录: $releaseDir"
if (Test-Path $releaseDir) {
    # ⚠️ 极其重要的安全防护：检测如果发布包里含有用户的数据文件夹，则绝对禁止强行覆盖清空！
    $hasUserDirs = Get-ChildItem -Path $releaseDir -Directory -ErrorAction SilentlyContinue
    if ($hasUserDirs) {
        $dirNames = ($hasUserDirs | ForEach-Object { $_.Name }) -join ", "
        throw "【安全终止】检测到发布目录 $releaseDir 中含有自定义文件夹: [$dirNames]。为防止丢失您的相册与素材数据，打包脚本已安全终止！请手动备份移动它们后再重新打包。"
    }
    Get-ChildItem -Path $releaseDir -File -ErrorAction SilentlyContinue | ForEach-Object {
        Remove-Item -Force $_.FullName -ErrorAction SilentlyContinue
    }
} else {
    New-Item -ItemType Directory -Path $releaseDir | Out-Null
}

$releaseExe = Join-Path $releaseDir $installerExeName
Copy-Item $exePath $releaseExe -Force

# 同步將 Tailscale 啟動腳本拷貝至發布包中
$batPath = Join-Path $repoRoot "一鍵啟動相冊(Tailscale版).bat"
if (Test-Path $batPath) {
    Copy-Item $batPath (Join-Path $releaseDir "一鍵啟動相冊(Tailscale版).bat") -Force
    Write-Host "[信息] 已將 Tailscale 啟動腳本拷貝至發布包"
}

# 自动生成快速开始引导说明文件，方便终端用户查阅使用
$quickstart = @"
$appName 快速开始
====================

1. 双击 安装本地IG.exe 启动。
2. 它会自动生成「本地IG」目录结构，随即启动本地服务并打开浏览器页面，
   生成目录和启动服务一次完成，不需要再点第二个程序。
   以后每次双击同样是直接启动服务。
3. 如果浏览器没自动打开，请手动访问：
   http://127.0.0.1:8765/local-ig.html

说明：
- 这是单文件绿色版，不需要安装 Python。
- 首次启动可能稍慢（系统会解压临时运行文件）。
- 首次运行 Windows 可能弹出 SmartScreen「Windows 已保护你的电脑」提示，
  这是因为程序没有购买代码签名证书，并不代表程序有问题。
  点击「更多信息」→「仍要运行」即可；不放心可先核对同目录
  SHA256.txt 的校验码与发布页公布的是否一致。
- 若被安全软件拦截，请将本程序加入白名单后重试。
- 自动更新：启动时会检查新版本，页面与脚本类小更新可自动应用
  （更新前保留备份，失败自动回退）；程序本体大版本更新会给出提示，
  按提示下载新版 安装本地IG.exe 替换旧文件即可，相册数据不受影响。
- 远程访问（可选）：默认只监听本机；需要从其他设备访问时，
  可用同目录的 一鍵啟動相冊(Tailscale版).bat 启动远程模式，
  远程访问需要访问令牌，不要把令牌发给不信任的人。
"@
Set-Content -Path (Join-Path $releaseDir "README_快速开始.txt") -Value $quickstart -Encoding UTF8

# 计算主安装包哈希校验码，确保防篡改与完整性校验
$sha = (Get-FileHash $releaseExe -Algorithm SHA256).Hash
"SHA256  $installerExeName`n$sha" | Set-Content -Path (Join-Path $releaseDir "SHA256.txt") -Encoding UTF8

Write-Host "[4/4] 打包 zip..."
# 将整个交付文件夹进行压缩打包，方便后续上传或分享
$zipPath = Join-Path $repoRoot "release\$appName-$Version-win64.zip"
Remove-Item $zipPath -Force -ErrorAction SilentlyContinue
Compress-Archive -Path (Join-Path $releaseDir "*") -DestinationPath $zipPath -CompressionLevel Optimal

# 生成自动更新清单 update-manifest.json + 热更新资产（失败不影响 zip 产物）
# 详见 docs/RELEASE.md：Release 资产需含 zip、update-manifest.json、
# release\assets 里的每个热更新文件、SHA256.txt。
try {
    $manifestBase = "https://github.com/TUTAjimha/local-ig-viewer/releases/download/v$Version"
    python scripts\make_update_manifest.py --base-url $manifestBase --exe-zip $zipPath --copy-hot-files (Join-Path $repoRoot "release\assets") --out (Join-Path $repoRoot "release\update-manifest.json")
    if ($LASTEXITCODE -ne 0) { throw "make_update_manifest.py 退出码 $LASTEXITCODE" }
} catch {
    Write-Host "[警告] 更新清单生成失败（zip 不受影响）：$_"
}

Write-Host ""
Write-Host "构建完成。可上传文件："
Write-Host "- $releaseExe"
Write-Host "- $(Join-Path $releaseDir "README_快速开始.txt")"
Write-Host "- $(Join-Path $releaseDir "SHA256.txt")"
Write-Host "- $zipPath"
Write-Host "- $(Join-Path $repoRoot "release\update-manifest.json")（自动更新清单）"
Write-Host "- $(Join-Path $repoRoot "release\assets") 里的每个热更新文件（逐个上传）"

