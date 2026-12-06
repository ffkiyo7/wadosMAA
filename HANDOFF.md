# 交接说明（2026-12-06，北京时间）

## 当前线上状态

- 运行根目录：`~/.wados-maa`（2026-11-24 切线；`~/.hermes` 只跑非 MAA 业务）。常驻：`io.github.ffkiyo7.wados-maa.daemon`（18170）、`io.github.ffkiyo7.wados-maa.cloudflared`（`maa.luxraykit.com`）。
- 线上部署：`main` 与 `~/Developer/wados-maa-deploy` 已部署至 `8b3f032`（12-06 手动抄作业及当天的修复，含 12-02 客户端过时/活动数据/截止提醒/适配推送与 12-04 剿灭按天打）。仓库对表（Depot）已开；iOS 后台自动续签已在 11-29、12-04 连续两次自动跑通（最新描述文件 12-11 23:47 到期）。
- Mac App：`~/Developer/forks/wados-maa-build/release-live`；iOS App：已装到 iPhone Air。**均未 push 到远端**。

## 待真机验证

- **12-06 手动抄作业（`1f8833d`）**：DS 地图上发起一次手动作业集、关卡详情页发起一次单份作业；故意停错界面看是否停下并提示。
- **12-06 剧情页由看门狗按字跳过（`8b3f032`，取代 `9f31bcd`）**：上游跳过模板和游戏字体对不上，恒 0.71 分；13:22 DS-1 卡在战后剧情，14:03 DS-2 卡在战前剧情。下次手动抄 DS 时看 run 日志里有无 `# watchdog: 剧情页，点跳过` / `剧情跳过确认框，点 ✓`，且接着打下一关。DS-1 那次其实打赢了，账本仍记失败。
- **12-06 Mac 抄作业页（`247ead9`）**：开打后「取消这次抄作业」应收起，打完能再开打。Mac App 发起的场次挪窗口靠 Wado's MAA 的辅助功能权限（守护进程发起的靠 `wados-maa-launcher`），12-06 时 Wado's MAA 未开。
- **12-04 剿灭按天打（`efaf4c7`）**：12-07（周一）早场应打一把、本周 0 → 370，晚场不打；之后每天早场一把，12-11（周五）满。
- **12-02 这一批（`220e2cc`）**：OCR 认客户端过时弹窗、活动截止 20:00 提醒、上游新增可导航关推送（等真实场景触发）。
- **12-01 热更新重试 & 11-27 代理失误暂停**：真机尚未遇到；发生时对照战报和 `runs/index.jsonl`。
- **Phase 4 收尾**：确认快捷指令触发续签（`resign.json` 的 `last_trigger == "shortcut"`）、真机走一遍 iOS 设置页 P2、证书 60 天告警。

## 已拍板的长期决定

- 不换语言（Rust / Swift / Go 都不换）。重新评估触发信号：守护进程 HTTP/TLS 反复出协议问题；解释器漂移再出事；证据批后正则解析仍是主故障且 maa-cli 上游不收补丁。
- 代理失误暂停关卡不按时间自动解除；自动定关继续维护；Depot 保持开启；iOS 继续用免费账号 + 无线自动续签；MaaCore 继续走 Beta；iOS 为日常主力遥控器，Mac App 定位为本机运维控制台（不追求新页面双端 1:1 对等）。

## 待办队列

1. **C 自动定关打分**：库存都够时改按「库存能撑天数」排序（基线：糖组 ~148 天、化合切削液 ~231 天、RMA70-12 ~110 天；一图流 / 企鹅物流接口口径见 `maa-remote/docs/spikes/yituliu-2026-09-08.md`）。
2. **D 抄作业收敛**（需先和用户确认，12-06 已上线自动/手动并存）：是否仍删除活动上线自动抄作业、自动暂停与让路，保留手动派发；并处理抄作业导航通用化（进度未知不当未通、区域入口不靠固定裁剪）。
3. **L0 直接读 `asst.log` 回调**（约 2.5–3 天，方案见 `maa-remote/docs/spikes/ASST_LOG_CALLBACK_2026-11-28.md`）：先影子对照，替代正则解析；顺带修代理失误批次数少算与掉落识别失败未告警。
4. **减法收尾**：清理残留 Discord 代码、`deploy.py` 旧 Hermes 模式与 `SKILL.md`、`roguelike.json` 残留、7900 字节回执上限、Mac App `RemoteConfig.autoPython` 回落 Hermes venv；#62 稳定后删旧摆窗救法。
5. **11-25 Review 残项**：`docs/REVIEW_2026-11-25.md` 中未修项（G1/G2/G4–G7/G10/G11、X2–X12、§5 公开仓脱敏）与主关空跑补跑未检查登录态。

## 常用运维与回滚

- 部署与备份目录在 `~/.wados-maa/backups/maa-setup/<时间戳>/`；回滚代码可 `git revert <sha>` 后按 `AGENTS.md` 重新部署并重启守护进程。
- 关掉 Depot：`python3 ~/.wados-maa/scripts/maa_action.py schedule depot off`。
- 切线一键回滚（仅极端情况，旧侧 `~/.hermes` 停在 11-24 09:52 快照，且新版 Mac App 拒绝读写 `~/.hermes`）：

  ```bash
  python3 ~/Developer/wados-maa-deploy/maa-remote/daemon/cutover.py --rollback ~/.wados-maa/backups/cutover-20261124T095249
  ```
