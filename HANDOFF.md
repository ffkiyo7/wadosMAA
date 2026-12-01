# 交接说明（2026-12-01，北京时间）

## 现在的状态

- 线上运行根目录 `~/.wados-maa`（11-24 切线）。常驻：`io.github.ffkiyo7.wados-maa.daemon`（调度 + HTTPS API，18170）、`io.github.ffkiyo7.wados-maa.cloudflared`（隧道 `maa.luxraykit.com`）。`~/.hermes` 只跑非 MAA 业务，别往那里部署。
- 代码：
  - 12-01 23:16 部署 `0a946d1`：证据批四项、Unknown 掉落修复、热更新断网重试一起上线。1143 个单测通过，ruff / pyright 0 问题，`swift test` 22 个通过，`deploy.py --standalone --check` ok，守护进程已重启，当天晚场没有被重跑，索引没有多出补记的行。
  - `main` 和部署 worktree 停在 `0a946d1`；`dev` 只多一个文档提交。**都没 push**（`main` 比 `origin/main` 多 47 个）。
  - 两个 App 都从部署 worktree 重编：Mac App 在 `~/Developer/forks/wados-maa-build/release-live`，iOS 已装到 iPhone Air（描述文件沿用 11-29 续签的，12-06 23:47 到期）。
- 11-27 09:44 部署修复批次后：1008 个单测通过，ruff / pyright 0 问题，`deploy.py --standalone --check` ok，守护进程已重启，调度状态正常（今天早场没有被重跑）。
- 仓库对表（Depot）11-27 00:28 已打开，11-27 04:30 第一次对表成功；11-27 08:00 早场刷 OS-9 成功（16 次，没有打空）。

## 11-26～27 这一轮做了什么

1. **评估文档**：`docs/EVAL_RUST_2026-11-26.md`。结论是不换语言，这个项目的问题从来不在性能上。理由和重新评估 Rust 的触发信号见对话结论，要点：
   - 守护进程的 HTTP/TLS 层反复出协议问题 → 只换那一层；
   - 解释器漂移再出事 → 考虑单个二进制；
   - 证据批做完后，正则解析仍是主要故障来源，而且 maa-cli 上游不收补丁 → 考虑自写执行器。
2. **OS-7 代理失误**（`df58cc9`、`bee28ee`，已部署）：
   - 根因：活动期自动定关对三个活动关打成同分 0.70（稀缺、效率都顶到 1，库存够 30 天，缺口记 0），按「理智/件」决胜，所以永远选 OS-7。OS-7 11-23 起 5 场全部代理失误、一次没打成，系统没有记住。
   - 改法：一块刷理智被打空时，同场改刷后备关；打空的关**暂停自动选**（不变量 #70）。证据只认 `runs/index.jsonl`（新字段 `fights`），没有时间到期；之后经 MAA 打成一次，或活动换了，就解除。手动选关永远放行，并保留后备关（#71）。
   - 顺带修了：失败分类、熔断、补跑原来拿整份日志判，被剿灭的真掉落干扰（11-24 早场因此被记成 `task_failed`），现在统一按每块刷理智判（#69）。
   - **真机没跑过**，第一次真发生代理失误时看战报和 `fights`。
   - 你自己在游戏里打（不经过 MAA），系统看不见。重录三星后要在 App 里手动选一次 OS-7，那一场跑成功才解除暂停。
3. **DEV_GUIDE §0.6 设计原则**（`bea83f4`）：一是证据留全，二是自动修复的门槛，附现有自动修复的盘点表。

## 已拍板的决定（11-26～27）

- 不换语言（Rust、Swift、Go 都不换）。
- 失败关卡冷却不按时间解除。
- 活动自动抄作业**降级为只支持手动派发**（D，未做）。其他功能不动。
- 自动定关继续好好维护。库存都够时**按「库存能撑天数」选关**（C，未做）。Depot 已重新打开。
- iOS 不买付费开发者账号，继续自动续签。
- MaaCore 继续走 Beta，跟不上了再说。
- 维护预算没法按人工小时算（代码主要由 agent 写），所以要求是「证据留全、少要人确认」。

## 接下来（建议顺序）

1. ~~先看今天两场~~：11-27 已确认，04:30 Depot 对表和 08:00 早场（OS-9）都成功。
2. ~~修复批次~~：11-27 09:44 已部署，一条一个提交：S1 `000a18e`、G8 `1287a5c`、X1 `acd8e62`、G9 `1649a98`、G3 `aad9d85`、G12 `a32fe60`、G13 `cb3bed8`。新增不变量 #72（拒绝 `~/.hermes`）。真机还没遇到过这些场景，以后改场次时间、超时强杀时留意战报。
   - G9 只是不再覆盖默认关；线上 `defaults.json` 现在的默认关是 1-7（之前被部署重置过），要用别的关得在 App 里重新设一次。
   - G12：`deploy.py` 不带 `--standalone`，但只设了 `WADOS_MAA_HOME`、没设 `HERMES_HOME` 时，仍然按独立模式部署（原有的隐式独立模式）。
3. ~~结构护栏~~：11-27 已装，`fc0fcf4`～`a9c2a25` 加一个文档提交，11-28 已合到 `main`；**未部署，也不需要部署**。「白名单不比 `main` 多」从此生效。
   - 四类白名单 8 / 5 / 14 / 72 条（依赖方向、多写入方的状态文件、缺测试的不变量、超阈值的函数），只减不增；层表和豁免表要你放行才能改。规则见 DEV_GUIDE §9「结构护栏」。
   - 健康报告（只读）：`python3 tools/health_report.py --home ~/.wados-maa`。11-27 第一次跑，近 30 天 46 场：成功 28、失败 8、取消 5、跳过 5，成功率 68%（早场 83%、晚场 64%、手动 50%）；失败里 `task_failed`、`proxy` 各 4，5 场走了救场。
   - 近 30 天 fix /（feat + fix + refactor）= 47%（maa-remote 49%）。索引不记错过和锁冲突，成功率偏高。
4. **证据批**（11-28 四项做完，12-01 23:16 已部署）。新发现、没改的：代理失误的战报批次数少算（汇总段每批是编号行，`_drop_batches()` 只认 `Drops:`，按 1 批计；打空判定和返还总数没错）；掉落识别失败（汇总次数 > 掉落批次合计）没告警，11-27 早场库存少记 9 次；`asst.log` 满 64 MB 轮转、只留一份旧文件，约 7 天一轮，`evidence_pack` 要在轮转前打包才拿得到旧场次的回调：
   - ~~每个定时场都在索引里留一行（包括错过、锁冲突、计划卡失败）~~：11-28 已在 `dev` 上做完（不变量 #74），12-01 23:16 已部署。没开跑的场记 `failed` + `missed` / `lock_conflict` / `plan_card` / `crashed`，守护进程补记错过（最多回看 7 天），早晚场每行带 `plan_card`；健康报告单列没开跑的场。部署要重启守护进程，之后第一次错过 / 锁冲突时看索引行的 `detail`；
   - ~~其他失败类型也统一判据~~：11-28 已在 `dev` 上做完（不变量 #75、#76），12-01 23:16 已部署。盘点表在 DEV_GUIDE §0.6。失败的日常行新增 `evidence`（任务块、那一行、返回码）和 `detail`；`task_failed` 必须定位到没做完的块，定位不到记 `unknown`；登录后掉线的任务整场判红；熔断只数正在打的那块；掉落不再截到 8 种；「跳过本场」留操作记录 `state/maa/skip_log.jsonl`，被跳过那场的行写明何时从哪个入口设的；没日志的场 `log` 是 null。部署后照常重启守护进程。盘点里发现、没改的：主关空跑补跑不看登录是否成功（11-20 晚场 StartUp 就 Error 还补跑）；进度文件 `fight.done` / `drops` 仍按整份输出算；
   - ~~按场次 id 一键打包证据~~：11-28 已在 `dev` 上做完，只读工具不用部署。`python3 tools/evidence_pack.py --home ~/.wados-maa <场次id>`，默认输出到 `~/Downloads`，脱敏规则见 DEV_GUIDE §9；
   - ~~离线对照 `asst.log` 里的回调 JSON，判断给 maa-cli 打补丁输出 JSONL（L1）值不值，可以的话优先提给上游~~：11-28 已做完，结论：25 个解析点里 18 个回调 JSON 能直接给出，但 L1 不值得做。`asst.log` 已原样记下每条回调，按 maa 进程 PID 切就能拿到，建议改走「直接读 `asst.log`」（约 2.5～3 天，先影子对照）；上游 issue 要点已写好，没提交。顺带发现 dev 上的代理失误批次数会少算（汇总段切不出批次，按 1 计）。见 `maa-remote/docs/spikes/ASST_LOG_CALLBACK_2026-11-28.md`。
5. **C 自动定关打分**：库存都够时缺口不再一律记 0，改按「库存能撑天数」排序。实测基线：糖组约 148 天、化合切削液约 231 天、RMA70-12 约 110 天。
6. **D 抄作业降级**：删掉活动上线自动抄作业、自动暂停和让路，保留手动派发。Mac 和 iOS 的开关要在同一个提交里一起删；先出规划，等放行再改代码。DEV_GUIDE §3.5、§5.5、§5.6 届时同步。
7. **减法收尾**：Discord 代码、`deploy.py` 的 Hermes 模式、`roguelike.json` 残留；#62 确认有效后删旧的摆窗救法。
8. **游戏知识的方向**（待验证）：能提交给上游的游戏改版修复，优先提给 MAA；只有我们用得上的导航逻辑，评估写成 maa-cli 加载的自定义资源（`tasks.json`）。maa-cli 加载自定义资源的方式还没查实。

9. ~~热更新断网重试~~：12-01 23:16 已部署（不变量 #77），**真机没遇到过**。
   - 起因：`2026-12-01-pm-220004`，22:00:13 起 `api.maa.plus` 的 5 个 IP 直连全部超时（mihomo 日志），`maa run` 在热更新这一步报 `Network error` 退出，任务一个没跑。22:14 实测直连已恢复，中间哪一刻恢复的不知道。maa-cli v0.7.8（上游主分支也一样）每次 `maa run` 都先做这步，失败就退出，`auto_update = false` 管不到它。
   - 做法：只重试，间隔 60 秒、最多 2 次；不用本地缓存兜底，不调 `check_interval`。日志每次重试和放弃各一行，进度备注同样两句（iOS 场次详情直接显示），失败单独记 `hot_update`，Bark 第一行写「联网更新没成，没有开始」。
   - 没覆盖：抄作业和 04:30 仓库对表也会 `maa run`，同样会死在这一步，这次没改。

另外 11-24 留下的事照旧：

- **Phase 4 验收**（`docs/specs/P4_AUTO_RESIGN_AND_P2.md`）：11-29 23:47 自动续签窗口打开后，看 `maa_ios_resign.py status`，以及快捷指令的 `last_trigger` 是否为 `shortcut`；真机走一遍设置页 P2；全部通过后勾 S4-5。
- **抄作业导航通用化**（等放行）：降级为只手动派发后仍然要做。「进度未知」不当成「没通」去补前置；区域入口识别不靠 `ZONE_OCR_TILES` 固定裁剪。
- 11-09 评审剩下的小尾巴见 `docs/REVIEW_2026-11-09.md`。

## 已知问题

- 11-25 Review 除修复批次外的一般和小问题还没修（见 `docs/REVIEW_2026-11-25.md` §6）。
- `deploy.py` 不带 `--standalone` 时直接报错退出（G12），部署一律带 `--standalone`。Hermes 模式代码还在，留到「减法收尾」删。
- 开发副本的守护进程也用 18170 端口，线上在跑时不能同时起。
- Mac App 的 `autoPython` 会挑到 Hermes venv（ROADMAP M1a）。
- 回执的 7,900 字节上限是 Discord 时代留下的；现在带 `data` 的回执本来就可能超过，而且已经没有消费方受这个限制，可以连同 #67 一起删。
- ~~11-21～23 的晚场在 `index.jsonl` 里没有行~~：查过，**其实有行**，三晚都是 `skipped` / `skip_reason=plan`（App 或终端设了「跳过本场」，快照里 `plan.skip=true`），没有战报、`log` 指向的文件不存在。谁在什么时候设的跳过查不到：`plan.json` 每天被覆盖，`plan skip-today` 不留操作记录（11-28 起留了，#75，部署后生效）。

## 回滚

- 12-01 23:16 部署：备份在 `~/.wados-maa/backups/maa-setup/20261201T231555/`。只撤热更新重试就 `git revert 0a946d1`，按 AGENTS.md 重新部署并重启守护进程。
- 11-27 09:44 修复批次部署：备份在 `~/.wados-maa/backups/maa-setup/20261127T094436/`。也可以在部署 worktree 里 revert 对应提交（见上面「修复批次」），按 AGENTS.md 重新部署并重启守护进程。
- 11-27 00:25 代理失误那次部署：备份在 `~/.wados-maa/backups/maa-setup/20261127T002545/`，或 `git revert bee28ee df58cc9`。
- 关掉 Depot：`python3 ~/.wados-maa/scripts/maa_action.py schedule depot off`。
- 切线一键回滚：会对 `io.github.ffkiyo7.wados-maa.daemon` 和 `.cloudflared` 先 `launchctl disable` 再 `bootout`，重启或重新登录也不会复活（G13 已修）。注意三点：
  - 重新切线前，两个标签都要先 `launchctl enable gui/$(id -u)/<label>`，再 `launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/<label>.plist`；
  - 旧侧 `~/.hermes` 用的是切线时（11-24 09:52）的状态快照，回滚不会把 `~/.wados-maa` 里之后的状态拷回去；
  - 回滚会把 `RemoteHermesHome` 写回 `~/.hermes`，但现在的 Mac App 拒绝读写那里，回滚期间要改用切线前的旧版 App。

  命令：

  ```bash
  python3 ~/Developer/wados-maa-deploy/maa-remote/daemon/cutover.py --rollback ~/.wados-maa/backups/cutover-20261124T095249
  ```
