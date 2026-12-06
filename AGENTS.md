# Wado's MAA

明日方舟自动化：`maa-remote/`（Python 后端 + 常驻守护进程 `maa_daemon.py`）、`gui/`（Mac 纯前端 SwiftUI App）、`ios/`（iOS 27 SwiftUI App）、`shared/`（共用 Swift 包 `WadosMAAShared`）。

- 分支：`dev` 提交，`main` 为已部署版本，部署 worktree `~/Developer/wados-maa-deploy` 固定在 `main`。
- 远端：`origin` = `github.com/ffkiyo7/wadosMAA`；`upstream-gui` 只作参考，**不再合并**。历史有上游签名提交，不要跑 `filter-branch` / `filter-repo`。
- 运行根目录：线上 `~/.wados-maa`（2026-11-24 已从 `~/.hermes` 切线，绝不再往 `~/.hermes` 部署）；开发副本 `~/Developer/forks/maa-remote-devhome`（`scripts` 软链到 `dev` 工作区）。**开发副本与线上共用 18170 端口，线上守护进程在跑时不能再起开发副本守护进程**。
- 先看参考：`maa-remote/docs/DEV_GUIDE.md`（§8 不变量、§12 Mac 接口、§13 守护进程与 HTTP API）、`HANDOFF.md`（现状、待办与回滚）。

## 验证与构建

```bash
# 后端（必须在 maa-remote/ 下跑）
python3 -m unittest discover -s tests
uvx ruff@0.17.3 check && uvx pyright@1.1.414

# 共用 Swift 模型
swift test --package-path shared

# Mac App（产物放仓库外）
xcodebuild -project gui/MeoAsstMac.xcodeproj -scheme MAA -configuration Release \
  -derivedDataPath ~/Developer/forks/wados-maa-build/<名字> \
  -skipMacroValidation -skipPackagePluginValidation build

# iOS App（产物放仓库外，真机安装）
xcodebuild -project ios/WadosMAAiOS.xcodeproj -scheme WadosMAAiOS -configuration Release \
  -destination 'generic/platform=iOS' -derivedDataPath ~/Developer/forks/wados-maa-build/<名字> \
  -allowProvisioningUpdates DEVELOPMENT_TEAM=DY725KK25V build
xcrun devicectl device install app --device <UDID> \
  ~/Developer/forks/wados-maa-build/<名字>/Build/Products/Release-iphoneos/WadosMAAiOS.app
```

Mac App 切环境：「设置 → 开发者 → 环境」，或 `defaults write io.github.ffkiyo7.MaaRemoteGui RemoteHermesHome '~/.wados-maa'`（删该 key 回开发副本）。

## 修改约束与设计约定

- **仓库 ≠ 运行时**：改 `maa-remote/` 必须部署到 `~/.wados-maa/` 才生效；排查线上看 `~/.wados-maa/`。
- **结构护栏**：`tests/test_structure.py`、`tests/test_ui_copy.py`、`tests/test_repo_guardrails.py` 守层依赖、单写入方、§8 不变量、复杂度、UI 禁用词与跨端边界。白名单 `tests/structure_baseline.json` 只减不增；`tools/structure.py` 的 `LAYERS` 和豁免表须经用户放行才能改。
- **跨端同步**：改后端 / `shared/` / App 接口时在同一个提交里一起改并验证，两个 App 都要能编过。
- **UI 取舍**：Mac 页面避免不必要的辅助标签和说明文字；iOS 按原生设计（高危确认用居中 `.alert` 不用贴底 `confirmationDialog`，Dynamic Type 封顶 AX2）。

## 部署 maa-remote

1. 跑通上面后端单测和静态检查。
2. `git -C ~/Developer/wados-maa-deploy merge --ff-only dev`
3. 检查 `~/.wados-maa/state/maa/run.lock` 与 `python3 ~/.wados-maa/scripts/maa_action.py schedule show`，确认无正在跑或 30 分钟内开跑的场次。
4. 在 `~/Developer/wados-maa-deploy/maa-remote` 跑：`python3 deploy.py --standalone && python3 deploy.py --standalone --check`
5. 重启守护进程（不杀正在跑的场次）：`launchctl kickstart -k gui/$(id -u)/io.github.ffkiyo7.wados-maa.daemon`
6. 动了 Mac / iOS App 时从 `~/Developer/wados-maa-deploy` 重编安装。

## 提交与协作方式

- Commit：`<type>: <中文一句话，写用户能看到的效果>`（`type` 限 `feat/fix/refactor/test/docs/ci/chore`，冒号后空一格，无末尾句号；禁止 `Co-Authored-By`、会话链接、`Generated with Claude Code`；由 `maa-remote/tools/check_commit_msg.py` 守门）。一个 commit 只做一件事，真机未验直说。
- 协作：全程中文、时间一律北京时间；多个问题一次问完并给推荐；用户说「只规划」时只出文档等放行；**不 push、不发 Bark / Discord** 除非明确要求。
- 硬约束：不吃理智药、不碎源石、不借助战；动游戏的流程必须持 `run.lock`。
