# 发布流程（EXE + 自动更新）

自动更新分两层：

- **热更新层**：`local-ig.html` 与下载/转换脚本等外部文件。程序启动时
  （可关）或点顶栏 🔄「检查更新」时，拉取 GitHub Release 里的
  `update-manifest.json`，逐文件 SHA256 校验后替换 exe 同级文件，
  备份在 `backup/<旧版本>/`，界面里可一键回滚。有下载/转换任务在跑
  时只登记待应用，任务结束或下次启动自动应用。
- **二进制层**：exe 本体变化时，在 manifest 里写 `min_exe_version`，
  旧版界面会提示下载新版安装包覆盖安装（独立 updater 替换 exe 的
  骨架在 `scripts/updater_exe.py`，Windows 实测后启用全自动替换）。

## 发布步骤

1. 改 `VERSION`（SemVer），在 `CHANGELOG.md` 顶部加本版条目，
   跑全量测试：`python3 -m unittest discover -s tests -v`。
2. Windows 上打包 EXE：

   ```powershell
   powershell -ExecutionPolicy Bypass -File scripts/build_release.ps1
   ```

   产物：`release/LocalAlbum-<VERSION>-win64.zip` 等。构建脚本末尾会
   自动生成更新清单与热更新资产（见第 3 步的等价命令），失败不影响 zip。
3. 生成更新清单（构建脚本已自动执行；纯热更新发布可单独跑）：

   ```bash
   python scripts/make_update_manifest.py \
     --base-url https://github.com/TUTAjimha/local-ig-viewer/releases/download/v<VERSION> \
     --notes-file release-notes.md \
     --exe-zip release/LocalAlbum-<VERSION>-win64.zip \
     --copy-hot-files release/assets \
     --out release/update-manifest.json
   ```

   纯热更新（不发新 exe）时去掉 `--exe-zip`；若新版热文件要求更高
   exe，加 `--min-exe-version <版本>`。
4. 在 GitHub 建 Release，tag `v<VERSION>`，上传全部资产：
   - `LocalAlbum-<VERSION>-win64.zip`
   - `update-manifest.json`
   - `release/assets/` 里的每个热更新文件（逐个上传，文件名不要改）
   - `SHA256.txt`
5. 发布说明写清：更新内容、SmartScreen 提示（无代码签名证书，
   「更多信息」→「仍要运行」）、如何回滚（界面 🔄 里「回滚上一版」）。
6. 用上一版程序点「检查更新」实测一遍：能查到新版 → 更新 →
   版本号变化 → 回滚恢复，再对外公布。

注意：manifest 里的 URL 必须是 `https://github.com/...` 域名，
热文件只能是白名单内的裸文件名，生成脚本会自校验，不合规直接报错。
