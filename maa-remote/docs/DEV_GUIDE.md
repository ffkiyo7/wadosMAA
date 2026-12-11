# 开发指南（基于当前代码实现）
面向维护后端、排查线上问题和修改跨端接口的人。事故经过见 [incidents/](./incidents/README.md)；项目概览见 [README.md](../README.md)。

> 2026-11-24 已完成生产切线：运行根目录为 `~/.wados-maa`（代码里沿用 `HERMES_HOME` 常量名），调度由 `maa_daemon.py` 负责，通知走 Bark，操作入口为 Mac App（§12）与 iPhone App（§13）。部分脚本里仍留有未拆完的 Discord 发送代码，但线上无 token，出口一律静默跳过（#63）。

## 0. 心智模型：仓库 ≠ 运行时
运行根目录（`$WADOS_MAA_HOME`）按 `WADOS_MAA_HOME` → `HERMES_HOME` → `~/.wados-maa` 解析（`maa_common.resolve_home()`）；解析到 `~/.hermes` 直接抛 `LegacyHermesHomeError`（与 `deploy.py --target-home`、Mac App 对齐，#72）。

| 仓库路径 | 部署目标 | 说明 |
|---|---|---|
| `scripts/*.py` | `$WADOS_MAA_HOME/scripts/*.py` | `deploy.py --standalone` 拷贝 |
| `scripts/*.swift`、`daemon/wados-maa-launcher.swift` | `$WADOS_MAA_HOME/scripts/{ocrbox,winmove,barkcrypt,wados-maa-launcher}` | `deploy.py` 编译（launcher 另作 Apple Development 签名） |
| `state/*.json` | `$WADOS_MAA_HOME/state/maa/*.json` | 种子 / 逐键合并（§7） |
| `config/maa-cli/**` | `~/.config/maa-cli/**` | `deploy.py` 拷贝（`tasks/daily.toml` 每场前由 `maa_daily.py` 重写） |
| `daemon/*.plist`、`*.yml.tmpl`、`rescue.html`、`icon.png` | `$WADOS_MAA_HOME/daemon/` | `deploy.py` 渲染 / 拷贝；装入 `~/Library/LaunchAgents/` 需人工一次 |
| `daemon/{init_daemon,rotate_tls,cutover}.py` | 不部署，直接从仓库运行 | 一次性运维脚本 |

改仓库后必须部署并重启守护进程，线上才生效；手改 `~/.wados-maa/scripts/` 下次部署会被覆盖（覆盖前自动备份）。

## 0.5 设备层：PlayCover
全部封装在 `scripts/maa_playcover.py`（纯 stdlib），`profiles/default.toml` 使用 `preset = "PlayCover"`、`address = "127.0.0.1:1717"`、`touch_mode = "MacPlayTools"`。核心事实：

- **拉起与退出**：`launch_game()` 走 `open -a <playcover_app_path>`（不用 `open -b`，游戏在跑时回 `-10670`）；`wait_for_game()` 轮询 MaaTools `SIZE`（120s）；`game_is_online()` 用 `pgrep -f <完整可执行文件路径>`；`close_game()` 发 MaaTools `TERM` → 等 30s → `pkill -f` 兜底 → 复核。MaaCore PlayTools 控制器不支持 Android `back`。
- **MaaTools 协议**（PlayCover MAA 分支 `4.0.0.maa`，`VERN = 4`）：TCP `127.0.0.1:1717`，先 `MAA\0`/`OKAY`，每帧 `>H` 长度 + 4 字节命令。`MaaTools.__enter__` 握手后发 `VERN`（`>I` 大端），低于 `MIN_MAATOOLS_VERSION`（4）或异常抛 `MaaToolsError`。`SCRN` 返回 RGBA（Retina 3840×2160 降采样到 1920 宽）；回 0 字节时回落 `screencapture -l<窗口号>`（需录屏权限，带标题栏偏移）。`TUCH` 按 1920×1080 坐标换算到 `SIZE` 空间发 Began + Ended。
- **独占虚拟屏与窗口恢复**：游戏不需要是前台 App，但窗口必须在某块屏台前，最小化/隐藏/被台前调度收进侧边栏时 `SCRN` 回 0 字节导致 MaaCore 刷 `ScreencapFailed`。运行环境独占 BetterDisplay 虚拟屏 `MAA-Game`（1920×1080）。`launch_game()` 在游戏未运行时通过 `ensure_window_restore()` 开启 `NSQuitAlwaysKeepsWindows` 让窗口恢复在上次虚拟屏位置（[2026-11-05](./incidents/2026-11-05-pm-screencap-failed.md)）。
- **挪屏与台前调度**：
  - 主预防（#62）：日常和抄作业开游戏前 `pause_stage_manager()` 临时关台前调度、跑完还原。
  - 兜底挪屏：`move_to_game_display()` 用 JXA 找 `MAA-Game` 范围并调 `winmove <pid> <x> <y>`（AX `kAXPositionAttribute`）。`winmove` 需调用方具备**辅助功能**权限（守护进程靠 `wados-maa-launcher`，Mac App 发起的场次靠 App 自身）。
  - 侧边栏缩略图（约 144×149，`kCGWindowIsOnscreen` 仍为真）：`window_shelved()` 识别缩略图，三道防线由 `settle_game_window()` 逐级升级（激活 → `front_finder()` 切访达再切回 → 仅 `allow_restart=True` 时 `restart_game()`），配合 `run_maa()` 每 5 秒查 `ScreencapFailed`（30s 节流不重启）与开局连接失败重开（[2026-11-08](./incidents/2026-11-08-am-window-shelved.md)）。
- **不用 MacSCK**：maa-cli 下会撞 `CGS_REQUIRE_INIT` 且需录屏权限，虚拟屏 + `SCRN` 更稳。

## 0.6 设计原则
1. **证据留全**：每个开着的定时场在 `runs/index.jsonl` 有且仅有一行（含错过、锁冲突、计划卡失败、崩溃、跳过，#74）；日常失败由 `daily_verdict()` 统一按块/结构化证据定性并写入 `evidence`（#69/#73/#76/#77/#78）；按场次 id 可用 `tools/evidence_pack.py` 一键打包脱敏证据。
2. **自动修复设门槛**：只有高频或单次代价大、且动作简单可靠的故障才写自动修复（代理失误熔断+补跑+后备关+暂停自动选、未登录重开、游戏中途退出续跑、连接失败重开、热更新断网重试、跑场关台前调度）；其余一律停下、写清原因并通知，一键重跑。

## 1. 全链路总图
```
wados-maa-daemon（LaunchAgent io.github.ffkiyo7.wados-maa.daemon，经 wados-maa-launcher 启动）
├── 内置调度器（北京时间，每 10 秒一 tick）           ├── HTTPS + SSE API（:18170，§13）
│   activity_watch  每 15 分钟 maa_activity_watch.py │     iPhone App：局域网直连 / Cloudflare Tunnel
│   depot           04:30 maa_depot.py（默认关）      │     /rescue 应急停止页
│   plan_card_am/pm 场前 10 分钟 maa_plan_card.py <场>│     写操作 → 子进程 maa_action.py
│   daily_am/pm     开跑时刻 maa_daily.py <场>        │
└── 证书到期巡检 / iOS 自动续签                       └── Mac App：子进程调 maa_action.py + 只读状态（§12）
                     │                                            │ 只写 plan/defaults/config 或派发
                     ▼                                            ▼
~/.wados-maa/state/maa/{config,defaults,plan,last_run}.json + run.lock + runs/
                     │  effective_plan(at, phase) = defaults ⊕ 当天 sessions.<场次>
                     ▼
maa_daily.py ── flock ── 探游戏进程 ── 快照 runs/<run_id>.json ── 开游戏
     └─ 渲染 daily.toml ─ maa run daily ─ 写 runs/<run_id>.progress.json
                              └─ 截图 ─ MaaTools TERM / pkill ─ 战报 runs/<run_id>-report.json ─ Bark
```
定时任务都是 `start_new_session=True` 的短命子进程，重启守护进程不杀正在跑的场次。

## 2. 组件清单
分层表权威定义在 `tools/structure.py` 的 `LAYERS`（单测 `tests/test_structure.py` 强制校验）：

- **L0 公共与协议**：`maa_common.py`（路径解析、三把锁、原子写、计划求值、`runs/index.jsonl`、`report_game_busy`）、`maa_playcover.py`（设备层）、`maa_tls.py`（证书/SPKI/Token 哈希）、`maa_notify.py`（Bark + `barkcrypt` 加密，永不抛 #63）、`maa_settings.py`（可改配置白名单 `FIELDS`）。
- **L1/L2 领域层**：`maa_upstream.py`（上游更新唯一实现 #60 与客户端版本记录）、`maa_farming.py`（一图流/企鹅抓取缓存与三项加权定关）、`maa_gamedata.py`（ArknightsGameData 地形与活动开放状态）、`maa_skland.py`（森空岛签名/练度/理智）、`maa_clearing.py`（作业链条目/导航闸门/理智预算）、`maa_copilot.py`（关卡索引、prts 客户端、练度匹配、本地记账）、`maa_schedule.py`（早晚场时间表与守护进程热重载）。
- **L3 执行器**：`maa_daily.py`（日常主链路）、`maa_depot.py`（每周仓库对表 + 练度后备 OperBox）、`maa_copilot_worker.py`（抄作业搜索与串行/手动执行）、`maa_plan_card.py`（早晚场准备：上游更新、刷新活动关、自动定关、清理与体检）、`maa_ios_resign.py`（iOS 无线自动续签）。
- **L4 入口与服务**：`maa_action.py`（唯一状态变更与派发入口，<1s 返回）、`maa_activity_watch.py`（每 15 分钟活动监控与自动抄作业排轮）、`maa_api.py`（HTTPS + SSE）、`maa_daemon.py`（唯一常驻守护进程）。
- **运维与工具（不部署或由 deploy 编译）**：`deploy.py`、`daemon/{init_daemon,rotate_tls,cutover}.py`、`scripts/{ocrbox,winmove,barkcrypt}.swift`、`daemon/wados-maa-launcher.swift`、`tools/{structure,health_report,evidence_pack,check_commit_msg}.py`。

## 3. 链路一：早晚场准备与自动定关（`maa_plan_card.py`，场前 10 分钟）
每天两场（`am` / `pm`，由调度器传 argv）。切线后跳过 Discord 发卡，其余准备步骤照跑（#40）：

1. **上游更新（仅早场）**：调 `maa_upstream.run_update(config, "plan_card")`，持 `run.lock`（持有者 `update`），顺序跑 `brew upgrade`（**只看 JSON 不看退出码**）→ `maa update --batch` → `maa hot-update --batch`（仅 Core 成功后跑，[2026-08-26](./incidents/2026-08-26-maaresource-out-of-sync.md)）。必须保留代理（`keep_proxy=True` + `config.upstream_proxy`），结果落 `upstream.json`，版本回写 `config.json`。失败时 `main()` 末尾 `raise` 供调度器记账。
2. **刷新活动关**：`refresh_activity_stages()` 跑 `maa activity Official`，通过 `persist_activity_snapshot()` 在 `state_lock()` 内重读合并写回 `activity_stages` / `all_supply_stages_open`。
3. **算本场自动定关**：重读配置后调用 `current_farming_result()` → `apply_auto_stage()` 写 `plan.json` 的 `sessions.<phase>`。
4. **清理与体检**：清理 >14 天 `runs/` 产物 → 森空岛每日体检（#56）→ 检查游戏客户端版本（App Store 比本机新且尚未确认过时则发一条普通 Bark 提醒，不挡场次，#78）。

### 当期活动识别（`current_activity_key()`，#80）
优先读 ArknightsGameData `activity_table.json` 中此刻开放且有关卡的活动（多期取开始最晚）；读不到再退回 `StageActivityV2.json`（字段名 `UtcExpireTime` **实际是 `TimeZone` 本地时间**，文件坏/缺一律返回空表不抛），最后退回 `activity_watch.json`（[2026-11-07](./incidents/2026-11-07-paused-watch-stale-activity.md)）。抄作业页、watcher、worker 均共用此入口。

### 材料缺口 → 自动定关（`maa_farming.py`）
- **候选集**（`candidate_stages()`，#42）：活动期优先看日历截止未过 → `config.activity_stages ∩ 上游导航键`；无活动或无带导航的活动关 → `1-7` + 当天开放资源本（`(now - 4h).weekday()`）。
- **三项加权分**（默认 `scarcity 0.5 / gap 0.3 / efficiency 0.2`，自动归一）：
  - **稀缺**：`best_perm / best_now ≥ 1.3` 才算活动更优，按首发 + 378 天（已复刻 end + 2 年）算剩余天数；
  - **缺口**：`(30 天消耗 − 库存) × itemValue / 本场可用理智`；
  - **效率**：候选集最优「件/理智」÷ 全历史最优。
- **数据源陷阱**：`times < 300` 不计；一图流 `stage/info` 常驻用哨兵 `4070880000000`（企鹅 `/zones` 用 `closeTime: null`）；`item/v7/value` 中 16 条 `itemValue == null` 不计价；`matrix.json` 用 ETag 条件请求。
- **降级**（#32）：抓不到用缓存；冷启动（<2 次对表）或 ≥4 周零消耗退回 `farming_manual_weights`（不写 `farming_drops` 上限）；查不到关卡永不猜关。`stage_source` 区分 `auto` 与手动，手动选关清空 `farming_drops` 但保留当天 `farming_fallback_stage`（#71）。

## 3.5 链路一半：活动监控与自动抄作业排轮（`maa_activity_watch.py`）
每 15 分钟一 tick，`activity_watch.lock` 防重叠：

- 无论自动作业是否暂停，均执行：每小时按上游提交刷新一次 `copilot/gamedata.json`（#80）；每天 20:00 发关卡/商店截止提醒（#81）；当期有关卡未适配时每小时 `ls-remote MaaResource`，有新增可导航关推「✅ MAA 新支持」（#82）。
- `is_side_story_heading()` 是「空窗 vs 格式变化」唯一判据（#19）；连续 2 次空快照才转 `idle`（#20）。活动切换时归档旧账本、清 `stage_state`、推「🆕 已上线」。
- 排轮收集 `索引 ∩ 上游导航键` 减去已通/教学/未开/当日上限（`daily_cap`）/退避（`backoff`），按数字关 → EX → S、每关先普通后突袭排序，现搜作业（≤6 关/tick），写入 `searches/<token>.json`（状态 `scheduled → queued → executing → executed/execution_failed`）。`queued` 超 20 分钟且无锁可放回 `scheduled`，`executing` 起绝不自动重排。
- `copilot/gamedata.json` 也是手动抄作业判导航的依据，因此**活动监控应保持开启**；停用自动开打用 `copilot auto off`。

## 4. 链路二：执行一场日常（`maa_daily.py`）
主流程 `execute(phase)`：
1. **抢锁与快照**：非阻塞抢 `run.lock`（持有者为 `update` 时最多等 `update_wait_minutes`；其余写 `last_lock_conflict_*` 返回失败 #23）→ 清理 >14 天产物 → 计划快照写入 `runs/<run_id>.json`（#10）→ `merge_last_run(..., new_run=True)` 置 `running`。
2. **跳过与探游戏**：`am/pm` 命中 `plan.skip` 直接记 `skipped`；命中 `game_is_online()`（「你在玩」，预算 5s，失败按离线 #24）走 `report_game_busy()` 记 `skip_reason=game_busy` 退出。
3. **预检与开游戏**：过 `upstream_hard_block()`（已确认客户端过时 #78 → 自愈上次中断更新 #79 → `maa_upstream.hard_block()` #60）→ `pause_stage_manager()`（#62）→ `verify_game_installed` → `launch_game` → `wait_for_game` → `settle_game_window(allow_restart=True)`。
4. **渲染 `daily.toml`**：重写 `~/.config/maa-cli/tasks/daily.toml`。固定任务链：
   `StartUp → [Annihilation] → Fight(刷理智) → [Fight(刷理智·续)] → Infrast → Recruit → Mall → Award → Custom(Home)`
   - **硬约束**：三个 Fight 块统一走 `_fight_block()`，硬编码 `medicine = 0`（只吃临期药 via `expiring_medicine`）、`stone = 0`、`series = 0`（#1–#3）；`Mall` 固定 `credit_fight = false`；掉落匿名上报由 `config.report_drops` 控制；`Mall` 物品列表过 `SAFE_MALL_ITEM_RE` 校验（#51）。
   - **第二刷理智块**：仅第一块有 `farming_drops` 时渲染，战报 key 为 `Fight2`（#44）。
   - **剿灭按天打**：`times = 1`（每天早场先打一把，**拿到合成玉**才记 `annihilation_game_day` 与本周账本 `annihilation_ledger`，没拿到晚场补）。开跑前由 `annihilation_progress()` 合并森空岛 `campaign.reward`（若 `synced_at` 早于本周一 04:00 则按 0 算）与本机账本；已满 1800 跳过，读不到照常进。
   - **基建与回主页**：`Infrast` 固定 `mode = 0`（不用无人机、不补碎片、宿舍不刷信赖），宿舍二次确认由用户资源 `resource/tasks/tasks.json` 的 `InfrastDormDoubleConfirmButton` 接管（#4，[2026-09-01](./incidents/2026-09-01-infrast-dorm-confirm-unverified.md)）；收尾 `Custom(Home)` 显式带 `Home@` 前缀（#5c，[2026-08-02](./incidents/2026-08-02-home-quickswitch-custom-error.md)）。
5. **执行与收尾**：`run_maa_resilient()` 跑 `maa run daily -v --batch`（注入 `MAA_CONFIG_DIR`、剔除代理 #11），每 5 秒刷新 `runs/<run_id>.progress.json`（#65）。`SIGINT` 经 `interrupt_once()` 记 130、`cancelled` 并走正常关游戏与还原台前调度（#64）。结束前 `capture_home_screenshot()` + `ocrbox` 校验主页（命中 ≥4 个 `HOME_MARKERS`，#5/#5b），`finally` 里 `close_game()` + `restore_stage_manager()`。最后回写掉落估算（未收录物品只记 `unindexed_drops` 不判失败 #73）、`daily_verdict()` 统一定性（#76）、写 `runs/<run_id>-report.json` / `runs/index.jsonl` / `last_run.json`、发 Bark 通知并只读刷新一次森空岛。

### 恢复策略
所有重开、补跑共用同一个 `maa_run_timeout`（3000s）预算；124（超时）/ 125（代理熔断）/ 126（游戏退出）/ 130（手动停止）为内部返回码，不触发连接/掉线重试。

| 情况 | 判据 | 动作 |
|---|---|---|
| 热更新连不上（#77） | 非零返回、出现 `Updating hot update files...` 且未完成、无任务开始 | 等 60s 重试最多 2 次，不碰游戏；放弃记 `hot_update` |
| 连接阶段失败 | `CONNECT_FAILURE_MARKERS` 且整趟无任务 Completed | 等 8s → `settle_game_window(allow_restart=True)` → 重开最多 2 次；放弃记 `screen_lost` 且不补跑 |
| 游戏没登录上 | StartUp 与紧接块均 `GameOffline` 且零进展（先 OCR 查是否客户端过时 #78，是则直接停） | 按 `[120, 300]`s 等待 + `conf_probe()` + `restart_game()` 重跑最多 2 次；放弃记 `offline`。登录后掉线不重开，标红记 `task_failed`（#61/#76） |
| 游戏中途退出（#68） | `GameExitWatch` 发现游戏 PID 消失或更换 | 立刻停 maa（返回 126）+ 记录崩溃报告路径 → `restart_game()` → `game_exit_plan()` 去掉已 Completed 块续跑最多 1 次；放弃记 `game_exited`（[2026-11-25](./incidents/2026-11-25-now-game-exited.md)） |
| 代理指挥失误（#69–#71） | 掉落出现「理智」且无真掉落；仅按当前刷理智块末尾连续计数 | 连续 2 次熔断（125）→ `_salvage_run()` 去掉 Fight 捞回基建/公招/商店/领奖（剩余 ≥300s）→ 主关零真掉落时 `_fallback_fight_run()` 改刷后备关 → 该活动关暂停自动选（[2026-08-07](./incidents/2026-08-07-proxy-failure-sanity-refund.md)） |
| 主关空跑失败 | 非零返回且 `fight_failed_dry()`（零批次零掉落） | `_fallback_fight_run()` 只打后备关（剩余 ≥300s，[2026-09-09](./incidents/2026-09-09-am-fight-dry-fallback.md)） |
| 台前调度收窗（#62） | 开游戏前 `GloballyEnabled` 为真 | 写 `stage_manager.json` 并临时关掉，`finally` 还原并删文件 |

### CLI 输出 → 中文
`progress_content()` 与 `extract_summary()` 是纯函数，原始 CLI 文本只落 `runs/*.log`（#9）。maa-cli 输出格式变化时改 `TASK_STEPS` 与这两处，用 `test_progress_and_summary_translate_cli_events` 验证。

## 5. 链路三：动作入口（`maa_action.py`）
> 旧 Discord 按钮/聊天与 `SKILL.md` 已在切线后停用，但 `maa_action.py` 仍是**唯一的状态变更与派发入口**（Mac App 直接子进程调用、iPhone App 经 `maa_api.py` 转发、终端直调），完整命令契约见 §12.1。

关键不变量与边界：
- 所有写动作必须 <1s 返回，长任务一律 `Popen(start_new_session=True)` 脱离会话派发（#6）。
- `plan set-stage` / `skip-today` / `fight` 必须显式传场次 `am` / `pm`，`now` 不可写入 `plan.json`；`plan.json` 跨日自动视为无覆盖。
- 关卡名过 `valid_stage()` 白名单；`run cancel` 先校验 `run.lock` 持有者为 `daily` / `copilot` 且 `ps -o command=` 核对命令行防 PID 复用后再发 `SIGINT`（#64）。
- 永不信任调用方，所有硬约束（不碎石、不吃非临期药、不借助战、锁与保护窗）在脚本与渲染层双重兜底。

## 5.5 链路四：自动抄作业（`maa_copilot.py` + `maa_copilot_worker.py`）
与日常共用 `run.lock` 和 `maa_action.dispatch_blocker()`（#13，早晚场前 25 分钟禁止派发）。手动与自动均经 `dispatch_batch()` 进入同一条 `run-batch` 执行链。

### 关键技术事实
1. **单作业导航**：`maa copilot` 不含导航，先在临时隔离 `MAA_CONFIG_DIR` 跑 `Fight(times=1)`（覆盖 `FightBegin` 为 `DoNothing`）+ `Custom(CopilotNavigationReady)`，退出码 0 且两段均 `Completed` 才开打。
2. **当期活动关走多作业（`copilot_list`）**：`maa run -vvv` 通过 `CopilotListLoadTaskFileSuccess` 判前一份通关（`list_outcomes()`）；单份超 `copilot_list_item_timeout`（1500s）无进展由 watchdog 终止；组表前逐份 `job_file_problem()` 预检（避免单份坏文件拖垮整张列表）。EX/S 区域入口导航未真机全验。
3. **突袭切换**：活动关由 `copilot_list` 的 `is_raid` 切；逐关路径由 `copilot_raid_switch_task`（空串即全局关闭突袭）控制（[2026-09-09](./incidents/2026-09-09-raid-switch-failed.md)）。
4. **prts 接口细节**：`-1` 为「无要求」哨兵；`level_keyword` 在新活动常静默退化（须探针比对 + 客户端过滤）；`stage_name` 兼有内部 id 与展示码，执行前统一改写为 stageId；`content.difficulty` 常为空，活动关默认普通+突袭。
5. **逐关日志偏移**：写 `# <时刻> copilot ...` 后必须 `flush()` 再记字节偏移，事后按偏移切本关输出（#33，[2026-09-09](./incidents/2026-09-09-copilot-log-marker-flush.md)）。
6. **解锁预检是单向的**：森空岛 zone 进度含剧情关，只提示「大概率未解锁」，永不当闸门（#29）。
7. **战后收尾**：非 `nav` 失败条目跑 `settle_after_battle()`（`CopilotSettleSkip` + `HOME_TASK_NAMES`，240s），收尾失败只写备注不改胜负（[2026-09-09](./incidents/2026-09-09-copilot-killed-in-post-battle-plot.md)）。
8. **接管弹窗与剧情页「跳过」按字认**（2026-12-06 DS-1/DS-2）：上游 `SkipThePreBattlePlot.png` 字体与游戏不匹配（恒 0.71 < 0.8），且 MaaCore 开打前用 `Matcher` 只认模板。因此 `maa copilot` 期间由看门狗 `_watchdog_target()` 每拍用 `ocrbox` 依次认：① 代理接管弹窗「确认要接管作战吗？」（下方约 100px 确认）；② 剧情跳过确认框「是否跳过剧情？」（右缘 +107 点 ✓，**必须先于跳过条识别**）；③ 右上同时有「自动」「跳过」的剧情条（右缘 −70 点跳过）。收尾 `CopilotSettleSkip` 与剧情关 `CopilotStorySkip` 改用 `plot_skip_task()` / `plot_confirm_task()` 按字认。

### 本地记账（`copilot/ledger.json`）
- 所需模式全部 `Copilot Completed` 才算通关；`record_copilot_attempt()` 仅 `won` 写时间戳，其余入 `attempts`（留 40 条）；「已通」判据 = 本地记账 或 森空岛该 zone 全清。
- 活动切换自动归档 `ledger-<key>.json`；非活动关记 `ledger-standalone.json`（永不归档，不参与自动排轮，#52，[2026-09-09](./incidents/2026-09-09-standalone-ledger.md)）；`seeded` 标记控制一次性种子（#30，[2026-09-09](./incidents/2026-09-09-ledger-seed-skipped.md)）。
- 当日失败上限 `auto_copilot_max_attempts_per_day`（2）只挡自动，不挡手动；账本损坏返回 `None` 不抛。

### 森空岛（`maa_skland.py`）与练度后备 OperBox
- 签名黄金向量由 `test_signing_golden_vector` 冻结：`MD5(HMAC-SHA256(path + query/body + t + header_ca))`，`t = now - 2`。干员名→charId 查本地 `battle_data.json` 的 `chars`。
- Token 仅从 stdin（`link`）或 `SKLAND_HG_TOKEN` 传入，永不进 argv/日志（#16）；cred 过期仅用 `hg_token` 自动重试 grant 一次。
- **静态快照口径**：响应反映上次登录游戏结算时刻的静态值（详见 [spikes/skland-player-info-2026-11-25.md](./spikes/skland-player-info-2026-11-25.md)）；理智可按 6 分钟/点估算，但每关开打前须再刷新。
- **OperBox 后备**（#53）：森空岛不可用时 `run_depot()` 顺手跑 `maa run operbox`，结果落 `copilot/roster-operbox.json`（不覆写 `roster.json`），严格 fail-closed（技能与模组要求一律判硬缺口，理智/zone 按未知）。

## 5.6 理智让路（`maa_daily.attach_sanity_yield()`）
估算理智 < 默认关 `apCost` 时仅置 `plan["farming"] = False`（保留剿灭）；估不出来一律照常刷（#26/#27）。

## 5.8 链路四之二：手动抄作业（`copilot manual *`）
直接认作业代码（`prts://s123` / `s123` 作业集，`prts://123` / `123` 单份），不依赖上游 `Stages/<前缀>.json` 导航（#83/#84）：
- `parse <代码>` / `match`（90s 上限）将预览写入 `copilot/previews/<token>.json`（30 分钟）。练度不够的作业不下发；每关还差哪几场和抄作业一览同一把尺子（`maa_plan_card.stage_pending()`），作业只打 `runs`（作业适配 ∩ 还差的难度），本期打完的关列出但不能勾。`match` 只出作业集，按普通 / EX / S 分区（`areas`），每区最多 2 组能打完该区剩下所有关的（按热度，挑出的作业相同的只算一组），打完的区不出。
- `start <token> <选项> [作业 id…]` 再拒一遍练度不够 / 本期已打完的作业，过 `manual_dispatch_blocker()`（要求游戏已在运行、无锁冲突）后派 `run-batch`。
- `_manual_run_locked()` 不启动也不关游戏，只 `settle_game_window()`：单份核对 `CopilotNavigationReady` + OCR 关卡名后直打（`navigate=False`）；作业集 OCR 当前页只打可见关，交 `copilot_list` 一次打完，按每条 `activity_key` 记账。

## 6. 状态模型
运行时状态全部位于 `$WADOS_MAA_HOME/state/maa/`（常驻守护进程配置与证书在 `$WADOS_MAA_HOME/daemon/`）：

- **核心配置与计划**：`config.json`（环境与阈值）、`defaults.json`（持久默认，硬约束 `medicine="expiring"`、`stone=0`）、`plan.json`（`{date, sessions: {am, pm}}`，跨日失效，绝不存 `now` 覆盖）、`manual_run.json`（手动场请求）。
- **运行记录与锁**：`last_run.json`（最近一场状态，`new_run=True` 时清 `RUN_SCOPED_LAST_RUN_KEYS` 并仅在持锁时写）、`runs/<run_id>.{json,log,png,progress.json}` 与 `<run_id>-report.json`（留 14 天，`resolve_run_artifact()` 兼容旧命名）、`runs/index.jsonl`（每场一行，满 600 裁至 500，写锁 `runs/index.lock`，#66）、`skip_log.jsonl`（留 300 行，#75）、`stage_manager.json`（仅跑场关台前调度期间存在，#62）。
- **业务状态**：`upstream.json`、`client.json`（#78）、`activity_watch.json`、`depot.json`、`farming/*.json`（一图流缓存）、`copilot/{ledger*.json,roster*.json,auto_pause.json,gamedata.json,searches/,previews/}`。
- **守护进程目录（`daemon/`）**：`daemon.json`、`secrets.json`（0600，不入库）、`scheduler.json`、`resign.json` + `resign.lock`、`tls/`（证书与巡检）、`reload.flag`、渲染后的 plist / tunnel 配置 / `rescue.html`。
- **三把锁**：`run.lock`（非阻塞 `flock`，含持有者 JSON 标记，#23）；`last_run.lock`（阻塞保护 `last_run.json` 合并）；`state.lock`（阻塞保护 `plan.json` / `config.json` 写入）。

### 6.1 状态文件格式版本（`schema_version`）
`config.json` / `plan.json` / `last_run.json` / `manual_run.json` / `depot.json` / `ledger*.json` 顶层均带 `schema_version`（当前为 1），经 `maa_common.check_schema()` 校验与内存逐级升级；读到更高未知版本时前三者拒跑（`config.json` 同时拒绝部署），`last_run.json` 宽读告警。`config.json` 迁移放 `deploy.CONFIG_MIGRATIONS`，仅删退役键走 `RETIRED_CONFIG_KEYS` 不升版本；`schema_version` 严禁进入 `PRESERVED_RUNTIME_CACHE_KEYS`（#58）。

### 6.2 配置项要点（`config.json`）
完整键与默认值以 `state/config.json` 与 `scripts/maa_settings.py`（`FIELDS` 白名单）为准。几个非显然约束：
- **用户改过的键记在 `config_meta`**，部署时保留线上值；降级开关永不许进 `FIELDS`。
- **`session_schedule`**：早场限 05:00–11:59，晚场限 12:00–23:59，计划卡固定提前 10 分钟，经 `maa_action schedule *` 修改后自动热重载守护进程。
- **`fight_times`**：生产值为 `2147483647`（配 `series = 0` 打空理智，规避 Beta MaaCore 有限次数多起一批）；真机测试不想耗理智可临时改 `0`，完事必改回。
- **`copilot_raid_switch_task`**：空串全局关闭逐关突袭切换。
- **`farming_stage_table` / `farming_manual_weights`**：仓库拥有，材料名须与 `depot.json` 的 `items[].name` 逐字一致，手工表优先于上游 `stages.json` 派生表，查不到永不猜关。

## 7. 部署链路（`deploy.py`）
仅保留独立模式（`--standalone`，或仅设 `WADOS_MAA_HOME` 未设 `HERMES_HOME`）；不带 `--standalone` 或目标指向 `~/.hermes` 直接退出码 2 拒绝（#72）。

```bash
python3 -m unittest discover -s tests -v
python3 deploy.py --standalone                 # 幂等部署；修改前备份到 backups/maa-setup/<时间戳>/
python3 deploy.py --standalone --check         # 只读体检：脚本/配置字节一致 + 产物存在 + 组件版本漂移
launchctl kickstart -k gui/$(id -u)/io.github.ffkiyo7.wados-maa.daemon
```

- **幂等与豁免**：`write_bytes()` 内容一致则跳过，否则原子替换（0600/0700）。`tasks/daily.toml` 是唯一允许内容不同的 maa-cli 配置（每场重写），`resource/tasks/tasks.json` 等一律逐字节校验（#4）。脚本名单唯一定义在 `deploy.SCRIPT_NAMES`（单测强制与 `scripts/*.py` 一致）。
- **状态合并（`deploy_state()`）**：`config.json` 逐键合并，保留 `PRESERVED_RUNTIME_CACHE_KEYS`（#25，[2026-09-02](./incidents/2026-09-02-deploy-overwrote-activity-stages.md)）和 `config_meta` 登记的用户配置，清掉 `RETIRED_CONFIG_KEYS`；`defaults.json` 仅首次复制并强制写死 `medicine="expiring"`、`stone=0`，保留用户设的 `stage`（含空串）。
- **新机器初始化**：部署 → `python3 daemon/init_daemon.py`（证书、Token、二维码）→ 在 `daemon/secrets.json` 填 Bark 密钥、`daemon.json` 设 `notify_backend: "bark"` → 装入两个 LaunchAgent plist 并 `launchctl bootstrap`（回滚过的机器先 `launchctl enable`）→ 系统设置给 `wados-maa-launcher` 开辅助功能 → iPhone 扫码配对。

### 7.1 版本记录（`config/verified_versions.json`）
记录最后一次真机跑通时的组件版本（`maa-cli`、`MaaCore`、`PlayCover`、`BetterDisplay`、`Arknights`；`MaaTools` 的 `VERN` 只记录不比对）。`deploy.py --standalone --check` 只读探测并输出 `versions` 与 `warnings`，版本漂移或探测失败只告警、不影响 `ok`。真机跑通后核对 `match: false` 项更新 `version` 与 `verified_at` 单独提交。


## 8. 不可破坏的不变量
改任何代码前先读这张表。由 `tests/test_structure.py` 守着：每条的「落点」必须用反引号写明一个真实存在的测试（`test_*` 函数、`*Tests` 类或 `tests/test_*.py`），测试改名、删了却没改这里会红；白名单 `invariants.missing_tests` 只减不增，现已清零（§9「结构护栏」）。**编号固定**（代码、测试、GUI 和其他文档按编号引用），删掉的编号不复用。来由在 [incidents/](./incidents/README.md)，表里标「来由」的那一列。

### 8.1 日常执行与任务文件
| # | 不变量 | 落点 | 来由 |
|---|---|---|---|
| 1 | `stone = 0`，永不提供任何入口 | `render_daily_toml` 字面量 + `normalize_plan` 强制 + `test_task_order_and_screenshot_guardrail` / `test_no_downgrade_switch_is_ever_editable` | — |
| 2 | `medicine = 0`，只用 `medicine_expire_days` 吃临期药；设置填 0 原样写 0（MaaCore 里 0 = 不吃临期药），不抬成 1 | 同上；`set_medicine()` 返回 `ok:false`；`test_zero_expire_days_eats_no_expiring_medicine_at_all` | — |
| 3 | `series = 0`（MaaCore 选当前理智支持的最大连战） | `render_daily_toml` 字面量 + `test_task_order_and_screenshot_guardrail` / `test_the_safety_literals_are_untouched_by_reporting` | — |
| 4 | 基建 `mode = 0` 实时排班、七类设施，不用无人机 / 不补碎片订单 / 宿舍不刷信赖；宿舍确认条由用户资源 `InfrastDormDoubleConfirmButton` 接管，所在的 `resource/tasks/tasks.json` 必须被 `--check` 逐字节守住、不得进豁免名单 | `render_daily_toml` + `infrast-smoke.toml` + `test_deploy_check_skips_daily_toml_but_still_guards_tasks_json` | [2026-09-01](./incidents/2026-09-01-infrast-dorm-confirm-unverified.md) |
| 5 | 截图在 `maa run` 之后、关游戏之前；CloseDown 不进任务链 | `execute()` 步骤 9/10 + `test_daily_screenshot_runs_before_close_game` / `test_task_order_and_screenshot_guardrail` | — |
| 5b | 日常战报截图必须 OCR 确认在主页；抄作业不受此约束 | `capture_home_screenshot()` / `verify_home_screenshot()` + `test_real_home_capture_is_accepted` / `test_home_gate_does_not_touch_copilot` | — |
| 5c | `Custom` 的 `task_names` 每项都带 `Home@` 前缀 | `HOME_TASK_NAMES` + `daily.toml` 注释 + `test_task_order_and_screenshot_guardrail` | [2026-08-02](./incidents/2026-08-02-home-quickswitch-custom-error.md) |
| 9 | 原始 CLI 文本不进通知与战报正文 | `progress_content` / `extract_summary` / `_copilot_summary` + `test_progress_and_summary_translate_cli_events` | — |
| 10 | 开跑后快照即冻结，改计划不影响本场 | `runs/<date>-<phase>.json` + 内存 plan + `test_plan_snapshot_is_frozen_after_start` | — |
| 11 | 所有 maa-cli 子进程显式注入 `MAA_CONFIG_DIR`（macOS 默认目录不是 `~/.config/maa-cli`） | `maa_subprocess_env()` + `test_every_maa_subprocess_passes_explicit_env` | — |
| 12 | 日常 `maa run` 剔除代理；`maa update` / brew 保留代理 | `maa_subprocess_env(keep_proxy=…)` + `test_maa_update_keeps_proxy_when_requested` / `test_upstream_proxy_fills_in_only_for_update_calls` | [2026-08-16](./incidents/2026-08-16-maa-update-without-proxy.md) |
| 44 | `drops` 上限只在有实测缺口时写，itemId 过 `SAFE_ITEM_ID_RE`；第二个 Fight 块永不带 `drops`、只在第一块有上限时渲染；`medicine/stone/series` 由 `_fight_block()` 一处写死；战报第二块 key 是 `Fight2` | `render_daily_toml()` / `_drops_table()` / `_fight_block()` / `farming_sections()` + `FarmingDropsTests` | — |
| 51 | 配置里的字符串列表写进任务文件前必须过白名单（`SAFE_MALL_ITEM_RE`，不合规静默丢弃不抛）；布尔走 `_toml_bool()`。渲染器不接受没校验过的外部字符串 | `_mall_item_list()` / `_toml_bool()` + `AwardAndMallOptionTests` | — |
| 59 | 主页入口永不切界面主题，纯源石兑换弹窗只点 ✗：9 个 `<入口>-Entry` 的 `onErrorNext` 不含 `SwitchTheme`；`OriginiteExchangeCancel` 的 `specificRect` 整个在 x ≤ 940；`<入口>Sanrio` 带 `rectMove` 把点击收进模板中间、离边 ≥ 1/5（终端离上沿 ≥ 25px） | `config/maa-cli/resource/tasks/tasks.json` + `test_sanrio_theme_entries_never_switch_theme_and_ship_their_templates` / `test_originite_exchange_popup_is_only_ever_cancelled` | [2026-11-02](./incidents/2026-11-02-home-theme-template.md)、[2026-11-05](./incidents/2026-11-05-originite-exchange-popup.md)、[2026-11-10](./incidents/2026-11-10-sanrio-home-layout-shift.md) |
| 61 | 掉线后的自动重启只在 `never_logged_in()` 三条全满足时做；登录后才掉线只报红（整场判红，#76）。撞上 `GameOffline` 的任务不得判完成；死掉那趟输出不交给战报；重启只有 `restart_game()` 一份 | `never_logged_in()` / `offline_tasks()` / `run_maa_resilient()` + `GameOfflineTests` / `OfflineRetryTests` / `OfflineExecuteTests` / `test_there_is_exactly_one_restart_implementation` | [2026-11-09](./incidents/2026-11-09-am-game-offline.md) |
| 68 | 游戏中途退出只由 `GameExitWatch`（`probe_game_pids()`）认：进程没了或换了一个；查不出来一律不算、永不抛。认出后立刻停掉 maa run、返回 `GAME_EXITED_CODE`，判进程排在摆窗救场之前（游戏不在就不 `open -a`）；日常每处真跑 maa run 的地方（`run_maa_resilient()` / `_salvage_run()` / `_fallback_fight_run()`）都带看门狗；重开只在 `run_maa_resilient()` 里做、只走 `restart_game()`，次数受 `game_exit_retry_limit` 管，接着跑的计划只由 `game_exit_plan()` 决定（只认汇总的 Completed，剿灭开过头不再进），不动快照；抄作业认出退出就停这一轮（`exited`）、不自动重开 | `GameExitWatch` / `probe_game_pids()` / `run_maa()` / `run_maa_resilient()` / `game_exit_plan()` / `_run_copilot_with_watchdog()` + `tests/test_game_exit.py` | [2026-11-25](./incidents/2026-11-25-now-game-exited.md) |
| 69 | 「代理失误、一次没打成」只有一个判据：按**每块刷理智自己的输出**（`farming_block_sections()` 切出 `[刷理智]` / `[刷理智·续]`）算 `fight_wiped_out()`，战报逐块那几行、整场判红、熔断后补跑、改刷后备关、索引 `failure` 和 `fights` 都用这一份，不许拿整场日志判（剿灭的真掉落会把它盖掉）。熔断只数正在打的那一块（`current_fight_lines()`）里只有返还理智的批次。主关打空且后备关没打过时，补跑（熔断才有）之后只走一趟 `_fallback_fight_run()` 改刷 `farming_fallback_stage`，复用它的开关和预算；后备关也打空照样熔断，不再往下试；打空的场照样判红 | `farming_block_sections()` / `fight_outcomes()` / `proxy_failures()` / `current_fight_lines()` / `_execute()` + `ProxyWipeFallbackTests` | 2026-11-23～25 OS-7 连续 5 场代理失误 |

### 8.2 计划与场次
| # | 不变量 | 落点 | 来由 |
|---|---|---|---|
| 5d | `skip` 只挡设它的那一场；`phase == "now"` 永远照跑 | `execute()` 的 `and phase != "now"` + `SessionDailyTests` | — |
| 39 | 计划覆盖按场次：`plan.json` 是 `{date, sessions: {am, pm}, updated_at}`，`effective_plan(at, phase)` 只叠 `sessions[phase]`；`now` 永远叠不到；旧的按天格式读成空、不迁移、不抛 | `plan_sessions()` / `effective_plan()` / `_today_override()` + `PlanTests` / `SessionDailyTests` | — |
| 40 | **保留核心**：晚场准备任务不跟随上游更新；无 Discord 时早/晚准备步骤（上游更新/活动探测/自动定关/清理/#56 体检）照常完成。**切线后退役**：计划卡两行 Discord 控件与登记表键 | `maa_plan_card.main()` / `build_components()` + `PlanCardPhaseTests` / `PlanCardNoDiscordTests` | — |
| 54 | **保留核心**：手动关不进 `plan.json`、不带 drops 和后备关；距开着的场次不足 `manual_run_blackout_minutes` 不发卡不派发（除非显式 `--force`）；`maa_daily.py now <token>` 核验 `manual_run.json`。**切线后退役**：`hermes:btn:maa-now:` 选关卡按钮链路 | `run_now()` / `run_local()` / `run_start()` / `manual_run_blackout_reason()` + `manual_run_stage()` + `ManualRunCardTests` | — |
| 71 | `plan set-stage` 手动选关清掉 `farming_drops`、留着当天自动算出的 `farming_fallback_stage`（和新关相同就清掉），手动选的关一次没打成时照样改刷后备关；没有上限就不渲染第二个刷理智块（#44）。`plan today` 只对 `stage_source == "auto"` 的那一场给出 `fallback_stage`，两个 App 的展示不变 | `set_stage()` / `_save_override()` / `plan_today()` + `test_picking_a_stage_by_hand_keeps_the_spare_stage_but_never_a_second_block` / `test_plan_today_only_shows_the_spare_stage_for_auto_sessions` | — |
| 74 | 每个开着的定时场（早 / 晚场日常）在场次索引里有且只有一行，没开跑的也算（`status = failed`，`failure` 见 §12.3）。开跑了由 `maa_daily.py` 写：没拿到 `run.lock` 记 `lock_conflict`（占着锁的就是同一场定时场时不记，那一场自己会写）；`_execute()` 抛出来的异常在 `execute()` 里补一行 `crashed`（带异常原文）再原样抛；已经写过一行的场（`marks["indexed"]`）不再补。没开跑的由守护进程补记，写之前都按「日期 + 场次」查索引，已有就不写，`run.lock` 正被同一场占着（终端在跑）也不写：当天判 `missed` 时按挡住它的原因记 `lock_conflict`（一直等 `run.lock`）/ `plan_card`（一直等同场计划卡）/ `missed`（守护进程没在跑、没走拍、进了保护窗）；过了当天才发现的最多回看 7 天补 `missed`，起点是 `last_slot` 和 `accounted_through` 里较晚的那天，那天关着的、现在关着的、停机前关着的、从没派发过的都不补；日常进程非零退出（或被硬超时停掉）却没留下这一场的行，补 `crashed` / `timeout`。计划卡错过不单记行；早晚场的每一行都带 `plan_card`（当天同场计划卡的结果），守护进程收到任务退出就先落盘 `scheduler.json`，同一拍拉起的日常读得到 | `report_lock_conflict()` / `same_session_running()` / `execute()` / `index_crash()` / `plan_card_result()` / `_tick_one_shot()` / `_index_unrun_session()` / `_backfill_unrun_sessions()` / `_index_exit_without_row()` / `has_session_row()` / `unstarted_run_row()` + `UnstartedSessionIndexTests` / `UnrunSessionIndexTests` | 2026-11-27 健康报告：索引不记错过、锁冲突，成功率偏高 |
| 75 | 「跳过本场」（`plan skip-today on` / `off`）每次都追加一条操作记录 `state/maa/skip_log.jsonl`（日期、场次、值、时刻、入口、pid），只有 `skip_today()` 经 `record_skip_change()` 写，写不进去只打一行 stderr、不挡跳过；入口按 `MAA_ACTION_SOURCE` 原样记（没带的是 `terminal`）。计划里跳过的场，索引行 `detail` 写明最后一次设跳过的时刻和入口、`skip_change` 指向那条记录，找不到就写明找不到、`skip_change = null`，不猜；没开游戏的场没有日志，`log` 是 null | `record_skip_change()` / `skip_detail()` / `skip_today()` / `report_plan_skip()` / `record_daily_run()` + `SkipLogTests` / `test_a_skipped_row_points_at_who_set_the_skip` / `test_a_run_that_left_no_log_writes_null_instead_of_a_dead_path` | 2026-11-21～23 晚场被跳过，查不到谁在什么时候设的 |
| 76 | 失败的日常场只按**能定位到的证据**判，判据只有 `daily_verdict()` 一份（`daily_failure()` 只取它的第一项）：`task_failed` 必须定位到没做完的任务块（`failed_blocks()`：maa-cli 收尾汇总的结果行，没有汇总才退回流式段；同一块哪一趟 Completed 就不算，Unstarted 是后果不算），返回码非零却一块都定位不到记 `unknown`；超时和游戏中途退出写当时开了头没收尾的那块，代理失误写打空那块（`fight_outcomes()` 的 `block` / `line`）。登录后撞上掉线弹窗的块（`offline_tasks()`，MaaCore 照报 Completed）也算没做完、整场判红（`run_ok()`）；返回码是 0 时 `task_failed` 只认这种块，报 Error 却已被补跑救回来的主关不算。判定结果和证据（`evidence` 的块名、那一行原文、返回码；`detail` 一句话）随这一行写进索引，看索引就知道为什么判成这样，不靠重跑 | `daily_verdict()` / `task_blocks()` / `failed_blocks()` / `run_ok()` / `failure_fields()` / `failure_detail()` / `record_daily_run()` + `FailureEvidenceTests` / `FailureCauseTests` | 2026-11-24 早场被整份日志的正则记成 `task_failed`；11-20 晚场每块都 Error，索引看不出是登录那一步就没过 |
| 77 | 日常每一趟 `maa run`（主趟、重开、补跑、改刷后备关）都经 `run_past_hot_update()`：只有死在热更新这一步、一个任务都没开始过（`hot_update_failed()` 四条全满足）才等 `hot_update_retry_delay` 秒重来，最多 `hot_update_retry_limit` 次，共用传进来的超时预算，不动游戏、不改任务文件。每次重试和放弃各写一行进运行日志和进度备注；放弃且整场没有任务开始过才记 `failure = hot_update`，有任务先失败就照旧归那一块（#76） | `run_past_hot_update()` / `hot_update_failed()` / `hot_update_gave_up()` / `headline_note()` / `daily_verdict()` + `HotUpdateRetryTests` | 2026-12-01 晚场 `api.maa.plus` 直连超时，`maa run` 直接退出，整场没跑 |

### 8.3 Discord 与按钮（及解耦后通知出口）
| # | 不变量 | 落点 | 来由 |
|---|---|---|---|
| 6 | 动作派发脚本异步启动长任务，不阻塞调用方 | `run_local()` / `run_start()` / `dispatch_batch()` / `start_copilot_search()` / `upstream_update()` 用 `Popen` + `test_action_long_runs_spawn_via_popen` | — |
| 7 | **切线后退役（编号不复用）**：独立模式不再写 `buttons.json`；过渡期 `buttons.json` 只能 merge，计划卡只碰 `hermes:btn:maa:` 前缀 | `maa_plan_card.main()` | — |
| 8 | **切线后退役（改由结构化白名单替代，编号不复用）**：过渡期下拉值经 `select_args` 查表，不直通 argv；场次写死在登记表 argv 里 | adapter 补丁 + `_stage_select()` + `_copilot_card_components()` + `test_every_control_carries_its_own_phase` | — |
| 14 | **切线后退役（编号不复用）**：过渡期抄作业按钮前缀 `hermes:btn:maa-copilot:`，过期由 `prune_expired_searches()` 清 | `maa_copilot.BUTTON_PREFIX` | — |
| 14b | **切线后退役（编号不复用）**：过渡期抄作业卡前缀 `hermes:btn:maa-copilot:card:`，`card.json` 必须在 `copilot/` 而不是 `searches/`；保留 `PREVIEWS_DIR` 与 `SEARCHES_DIR` 隔离约束 | `CARD_BUTTON_PREFIX` / `CARD_PATH` + `copilot_card()` + `CopilotCardTests` | — |
| 41 | **保留核心**：抄作业轮只在 `scheduled` / `queued` 状态可取消。**切线后退役**：已排程卡的 Discord 按钮键约束 | `build_scheduled_card()` / `CANCELABLE_STATUSES` + `ButtonRegistryTests` | — |
| 63 | **扩展保留（覆盖 Bark + `maa_notify.py`）**：通知出口（Discord / Bark / `barkcrypt`）永远不是执行的前提：缺配置 / token / 密钥、加密失败、网络或 HTTP 错误、建子区失败都只记一行日志、永不抛给业务主流程；日常与抄作业照常跑完并落盘 `last_run.json` 与 `runs/<run_id>-report.json`。共用的 `report_game_busy()` / `report_lock_conflict()` 只在状态写不进去时抛 | `maa_notify.notify()` / `discord_outlet()` / `notify()` / `open_thread()` / `write_report_file()` + `test_notify.py` / `DiscordOptionalTests` / `CopilotReportOutletTests` | REVIEW_2026-11-09 §1.1 |
| 67 | **扩展保留（`ios` 与 `gui` 同等）**：回执三段：`maa_action.py` 每行回执都带 `ok` / `code` / `message`，`detail` 可选。GUI / iOS 会调到的命令每个 `return` 都用 `done()` / `refuse()` 写明 `code`（小写短码），`message` 只写给玩家看的一句话（过 `test_ui_copy`），异常文本与路径放 `detail`。`is_app_source()`（`gui` / `ios`）不把 `detail` 拼进 `message`；非 App 调用时 `emit()` 把 `detail` 接回 `message`，整行仍 ≤ 7900 字节 | `is_app_source()` / `Reply` / `done()` / `refuse()` / `emit()` / `main()` + `tests/test_receipts.py` / `test_gui_receipts_have_no_implementation_words` | REVIEW_2026-11-09 §3.5 |

### 8.4 锁、闸门与设备
| # | 不变量 | 落点 | 来由 |
|---|---|---|---|
| 13 | 抄作业与日常互斥（`run.lock`），场次前 `copilot_blackout_minutes` 内拒绝派发。闸门只有一份 `dispatch_blocker()`，三处各查一次：`start_copilot_search()`（被挡什么都不写）、`cmd_search()`（被挡改 `scheduled` 写原因）、`cmd_run_batch()`（抢到锁后只查三条时间闸门） | `dispatch_blocker()` + worker `run_lock(blocking=False)` + `test_the_gate_has_exactly_one_implementation` / `ManualCopilotPathTests` | — |
| 23 | Depot 不在计划卡链路内跑，独立定时任务只做 7 天到期检查；日常抢锁失败必须写 `last_lock_conflict_*`、发通知、写一行 `lock_conflict` 索引（#74）、返回失败；`merge_last_run()` 必须持专用锁 | `maa_depot.main()` / `report_lock_conflict()` / `last_run_lock()` + `test_cron_entry_checks_due_without_starting_depot_early` / `test_conflict_is_recorded_without_overwriting_the_active_status` / `test_last_run_merge_holds_its_dedicated_lock` | — |
| 24 | 每条自动链路在拿到锁之后、`launch_game()` 之前探测游戏进程，在跑就跳过并发 Discord、写 `last_run`（日常 `skipped`/`game_busy`；Depot `skipped_busy` 不动 `snapshot_at`；抄作业放回 `scheduled`）。`now` 永不跳过。探测永不抛、预算 `game_probe_timeout`，不复用 `wait_for_game()` / `settle_game_window()`，实现只有一份 | `game_is_online()` + `report_game_busy()` + `AUTO_PHASES` + `test_there_is_exactly_one_probe_implementation` | — |
| 36 | 每开新一关前查距下一场是否够 `auto_copilot_min_lead_minutes`；三条时间闸门（blackout / Depot 窗口 / 时间预算）只有一份，在 `maa_action.py` | `min_lead_reason()` / `_copilot_blackout_reason()` / `depot_window_reason()` + `CopilotTimeBudgetTests` | — |
| 60 | 上游更新只有一份（`maa_upstream.run_update()`），全库只有它调 `maa update` / `hot-update` / `brew upgrade`，期间持 `run.lock`。开跑前 `hard_block()` 只在钉住项被改、或上次更新不自洽时拒跑；开发副本只检查不更新 | `run_update()` / `hard_block()` / `update_gate()` + `tests/test_upstream.py` | [2026-08-26](./incidents/2026-08-26-maaresource-out-of-sync.md)、[2026-09-07](./incidents/2026-09-07-hot-update-libgit2-proxy.md) |
| 62 | 动游戏的流程（日常 `execute()`、抄作业 `_batch_run_locked()`）在拿到 `run.lock` 之后、`launch_game()` 之前 `pause_stage_manager()`，在 `finally` 里**关完游戏之后** `restore_stage_manager()`；成功、失败、`KeyboardInterrupt` 都要还原。关之前必须先把原状态落盘（`state/maa/stage_manager.json`），落盘失败就不关；原本关着就不动也不还原；遗留文件以它为准、不得被覆盖。两个函数永不抛。单测不许真的读写 `com.apple.WindowManager`（`_isolation` 审计钩子拦 `subprocess.Popen`，`guard_devices()` 默认把两个函数桩成空操作） | `pause_stage_manager()` / `restore_stage_manager()` + `StageManagerTests` / `StageManagerExecuteTests` / `test_stage_manager_is_paused_before_launch_and_restored` | [2026-11-08](./incidents/2026-11-08-am-window-shelved.md) |
| 64 | **扩展保留（补充 `--run-id` 校验）**：`run cancel [--run-id <run_id>]` 只给核对过的进程发 SIGINT：持有者必须是 `daily` / `copilot`，传入 `--run-id` 时必须严格匹配 `run.lock.run_id`（不一致返回 `run_changed` 拒绝），pid 的命令行必须真有 `maa_daily.py` / `maa_copilot_worker.py run-batch`（按文件名比，不按子串），否则 `ok=false` 什么都不发。被停的一方只让第一次 SIGINT 打断（`interrupt_once()`），不补跑、不截主页，照常关游戏、还原台前调度（#62）、发战报，终态 `last_run.status = cancelled`（抄作业的轮记 `canceled`、不记开打前失败），返回 130；放锁随进程收尾 | `run_cancel()` / `_is_run_process()` + `maa_common.interrupt_once()` / `CANCEL_EXIT_CODE` + `execute()` / `_batch_run_locked()` + `RunCancelTests` / `CancelledRunTests` / `test_run_cancel_checks_expected_run_id` | REVIEW_2026-11-09 §2.2 |
| 78 | 游戏客户端过时只在**游戏真弹出**「客户端版本已过时」时挡：日常没登录上时先截图 OCR（同时认出「客户端」「过时」），认出来就不再重启、整场判 `client_outdated`（排在 `offline` 前），补跑按 `OFFLINE_GAVE_UP` 跳过，并由 `mark_client_outdated()` 在 `state/maa/client.json` 记下当时本机版本；之后日常开跑前（`upstream_hard_block()`）和抄作业派发（`dispatch_blocker()`）都被 `client_outdated_reason()` 挡住，直到 PlayCover 里的本机版本号变了自动失效——没有手动开关。计划卡查到 App Store 版本更新只发一条普通 Bark，**永不挡场次**；查不到商店版本保留上次的值。`client.json` 只有 `maa_upstream` 写；更新完不补错过的场 | `check_client_version()` / `mark_client_outdated()` / `client_outdated_reason()` / `_stop_for_outdated_client()` / `daily_verdict()` / `dispatch_blocker()` + `ClientVersionTests` / `DailyOutdatedClientTests` | 2026-12-02 早场客户端 2.7.91 落后商店 2.8.01，MAA 当成没登录上重启了三趟 |
| 79 | 日常开跑前自愈（只在线上根目录）：先修 MaaResource 的 git 残留（删 `.git/index.lock`，工作区和 HEAD 不一致就 `reset --hard HEAD` 回到本地最近的完整版本），上游记录显示上次更新没收尾（`inconsistency()`）就在调用方已持有的 `run.lock` 里按 `self_heal` 重跑一次（不含 maa-cli）；重跑也救不回来交给 `hard_block()` 挡场并发时效性提醒 | `repair_resource_repo()` / `heal_interrupted_update()` / `upstream_hard_block()` + `SelfHealTests` | 每小时拉资源后被打断的概率变大 |

### 8.5 部署与状态文件
| # | 不变量 | 落点 | 来由 |
|---|---|---|---|
| 19 | 只有「查询成功且确实无活动」才清空活动关，格式不可辨认一律抛；闸门与解析器共用 `is_side_story_heading()`；`deploy.py` 不得用种子覆盖线上 `activity_stages` | `activity_snapshot()` + `test_snapshot_gate_and_parser_agree_on_what_a_heading_is`；`PRESERVED_RUNTIME_CACHE_KEYS` | [2026-09-02](./incidents/2026-09-02-deploy-overwrote-activity-stages.md) |
| 25 | 由线上进程写回的运行时缓存键必须列入 `PRESERVED_RUNTIME_CACHE_KEYS`（线上有值一律保留，种子只首次兜底）；新增此类键必须同步加 | `deploy_state()` + `test_every_known_runtime_cache_key_is_preserved_on_deploy` | [2026-09-02](./incidents/2026-09-02-deploy-overwrote-activity-stages.md) |
| 58 | 状态文件读时校验、写时带 `schema_version`（§6.1）；`config` / `plan` / `manual_run` 遇未知更高版本拒跑，`last_run` 告警宽读；所有读取都过 `check_schema()`；`schema_version` 不进 `PRESERVED_RUNTIME_CACHE_KEYS` | `check_schema()` / `*_SCHEMA_VERSION` + `migrate_live_config()` + `tests/test_state_schema.py` | — |
| 65 | **扩展保留（覆盖日常 + 抄作业与 `run_id` 命名）**：本场进度文件 `runs/<run_id>.progress.json`（日常 `kind="daily"`、抄作业 `kind="copilot"`，均含 `run_id`）：字段只增不改语义（改语义就升 `schema_version`）；写失败（含解析异常）只打一行 stderr，绝不影响跑场；`RunProgressFile` / `CopilotProgressFile` 的方法永不抛；GUI 只读不写。日常 `notes` 文本只来自 `PROGRESS_NOTES`、步骤名只来自 `PROGRESS_STEPS`，两者都在 `test_ui_copy` 的禁用词扫描里；只在恢复点加 note，不改控制流 | `RunProgressFile` / `CopilotProgressFile` / `run_maa()` / `_execute()` / `_batch_run_locked()` + `ProgressFileTests` / `CopilotBatchExecutionTests` | REVIEW_2026-11-09 §1.3 |
| 66 | **扩展保留（覆盖抄作业 `report`/`progress` 与 `run_id` 五类文件）**：场次索引 `runs/index.jsonl` 只追加：日常（含手动场）和抄作业每场结束写一行（`id == run_id`，带 `report`/`progress`/`log` 路径；五类产物均以 `run_id` 命名、互不覆盖，读取层兼容旧 `<日期>-<场次>` 命名）。一行一次 `O_APPEND` 写入、持 `runs/index.lock`；超过 `RUN_INDEX_TRIM_AT` 行才在同一把锁里裁到最近 `RUN_INDEX_KEEP` 行；`cleanup_run_files()` 不碰这两个文件。`append_run_index()` 永不抛，写不进去只打一行 stderr；日常一场只写一行。字段只增不改语义，读的一方跳过坏行和更高版本的行；GUI 只读不写。全库只有 `maa_daily.py` / `maa_copilot_worker.py` 和守护进程（补记没开跑的定时场，#74）调它 | `append_run_index()` / `read_run_index()` / `record_daily_run()` / `record_copilot_run()` / `resolve_run_artifact()` + `tests/test_run_index.py` / `DiscordOptionalTests` / `CopilotBatchExecutionTests` | REVIEW_2026-11-09 §1.2 |
| 72 | 运行根目录永不是 `~/.hermes`：`resolve_home()` 解析结果（展开 `~`、解析符号链接和尾斜杠后）等于当前用户的 `~/.hermes` 就抛 `LegacyHermesHomeError`，判断只有 `refuse_legacy_hermes_home()` 一份，`init_daemon.py` / `rotate_tls.py` 的 `--home` 和 `deploy.py --target-home` 都走它；`deploy.py` 不是独立模式时直接报错退出，走不到 Hermes 模式 | `refuse_legacy_hermes_home()` / `resolve_home()` / `deploy.main()` + `test_resolve_home_refuses_the_legacy_hermes_home` / `LegacyHomeArgumentTests` / `DeployRefusesHermesModeTests` | REVIEW_2026-11-25 G12 |

### 8.6 材料推荐与自动定关
| # | 不变量 | 落点 | 来由 |
|---|---|---|---|
| 31 | 材料缺口是后台计算：`apply_auto_stage(result, phase)` 写那一场的 `stage`（同一字段）+ `stage_source="auto"` + `farming_drops` / `farming_fallback_stage`；用户手动选过的那一场当天不再自动改；`stage_source` 必须在 `PLAN_SESSION_FIELDS`；排序只用三项加权分；降级期照样定关但标出原因、不写 `drops` | `farming_result()` / `auto_stage()` / `apply_auto_stage()` + `FarmingScoreTests` / `FarmingAutoStageTests` | [2026-09-08](./incidents/2026-09-08-farming-select-removed.md) |
| 32 | 材料推荐每条降级路径都不抛且必须可见（`degraded_reasons`）；永不猜关 | `load_market_data()` / `farming_result()` / `farming_note()` / `consumption_rates_window()` + `FarmingScoreTests` / `FarmingFetchTests` | — |
| 38 | 材料 → 关卡以上游 `stages.json` 的 `NORMAL_DROP` 为主、手工表补充且优先（合并不是替换）；映射是有序候选列表、在候选集里取命中；有掉率按「理智/件」挑，否则启发式；没有主掉落的关也留在表里；读取失败降级成空表 | `stage_drops()` / `material_stage_candidates()` + `FarmingAutoStageTests` / `FarmingScoreTests` | — |
| 42 | 活动未结束时候选集只有 `activity_stages ∩ 导航键`，结束当天退回 `1-7` + 资源本；判「还在」优先看日历。只管自动定关 | `candidate_stages()` + `FarmingCandidateSetTests` | — |
| 43 | 外部数据抓取任何失败都不抛（缓存或空 + 原因）；缓存 0600、`matrix.json` 用 ETag；统一 UA，卡上带数据来源行；数据不 vendor 进仓库；单测一条都不许碰网 | `load_market_data()` / `_fetch_cached()` / `SOURCE_LINE` + `FarmingFetchTests` | [2026-09-02](./incidents/2026-09-02-unit-test-hit-prts.md) |
| 45 | 理智查表两级 fail-closed：上游 `stages.json` → 一图流 `stage/info` **本地缓存**（只读不发请求）；都没有返回 `None`、条目不入轮。第二级是为 EX 关加的 | `cost_lookup()` + `FarmingExCostFallbackTests` | — |
| 70 | 代理失误、一次没打成的活动关暂停自动选，**证据只有场次索引**（不另存状态）：`proxy_paused_stages()` 逐行看日常行，每关只认最后一件事——新行看 `fights` 的 `wiped` / `times > 0`，没有 `fights` 键的旧行 `failure == "proxy"` 算打空、`status == "success"` 算打成。没有时间到期，解除只有两条：之后打成过一次；这关不在当前 `activity_stages` 里（当期活动开始之前的行也不算）。`candidate_stages()` 跳过它并在候选说明里写原因，全被暂停就退回 1-7 + 资源本；手动选关永远放行（选关列表照样列出，说明里写重试办法）。读不出来一律当没有暂停、不抛 | `proxy_paused_stages()` / `proxy_paused()` / `candidate_stages()` / `_stage_choices()` + `ProxyPauseTests` | 2026-11-23～25 OS-7 连续 5 场代理失误 |

### 8.7 理智让路与 Depot
| # | 不变量 | 落点 | 来由 |
|---|---|---|---|
| 22 | Depot 只有退出成功、任务 Completed、有 `done=true` 非空库存且清理成功才替换真值 | `run_depot()` / `parse_depot_output()` + `test_parser_accepts_only_the_final_complete_depot_callback` / `test_failed_real_scan_never_calls_the_snapshot_writer` | — |
| 26 | 刷理智与剿灭是两个独立开关；理智让路只摘刷理智、永远保留剿灭；估算失败照常刷 | `render_daily_toml` 的两个 `if` + `attach_sanity_yield()` + `SanityYieldTests` | — |
| 27 | 理智让路的判据只有「估算理智 < 默认关 `apCost`」；任何读不出 → `farming = True`；让路必须写明理由 | `attach_sanity_yield()` + `test_an_unreadable_estimate_farms_as_usual` / `test_a_throwing_probe_never_takes_the_farming_block_away` | — |
| 53 | 练度后备快照读不到的字段一律按「不满足」（`source == "operbox"` 时技能与模组记硬缺口）；落单独文件、取 `fetched_at` 新的一份；OperBox 失败不影响 Depot | `load_roster()` / `check_op_requirements()` / `skland_unavailable()` / `run_operbox()` + `OperBoxFallbackTests` / `OperBoxRosterTests` | — |
| 73 | 日常掉落记账（`record_farming_drops()` → `maa_depot.record_drops()`）只有真异常算 `inventory` 判红：掉落格式错误（空名、数量 ≤ 0）、没有 item_index、读写 `depot.json` 失败。item_index 里查不到的名字（MaaCore 的 `Unknown`、还没进索引的新物品）只跳过这一项、其余照记、**不判红**，名字和数量写进战报备注和索引行 `unindexed_drops`（没有就不写这个键）；家具 `NON_DEPOT_DROP_ITEMS` 静默跳过、不算在内。掉落一种都不截：`_drop_pairs()` 返回全部种类，记账、战报、进度文件同一份 | `record_drops()` / `record_farming_drops()` / `inventory_notes()` / `record_daily_run()` / `_drop_pairs()` + `UnindexedDropTests` / `AllDropsRecordedTests` / `test_drops_missing_from_the_item_index_are_skipped_and_returned` | 2026-11-28 早场 `Unknown × 1` 把打完的一场判成 `inventory`；2026-11-23 手动场 1-7 掉了 9 种，第 9 种龙门币 ×2016 没记账 |

### 8.8 抄作业
| # | 不变量 | 落点 | 来由 |
|---|---|---|---|
| 15 | 三个降级开关（忽略练度 / 理智药 / 助战）一个都不许出现，连字面量都不许进脚本；只接受 `ratio == 1.0` 且无软硬缺口的作业 | `_fight_one()` + `pick_perfect_candidate()` + `CopilotDowngradeGuardTests` | — |
| 16 | 森空岛 / 鹰角 token 永不经通知、argv、agent；`copilot/` 下文件 0600 | `maa_skland.py` + `test_skland_files_are_0600_after_link` / `test_skland_cli_never_accepts_token_in_argv` | — |
| 17 | 抄作业关卡只接受本地 `stage_index` 精确查表，不猜别名 | `valid_copilot_stage()` + `test_valid_copilot_stage_uses_exact_stage_index_lookup` | — |
| 18 | 自动与 `copilot find` / `copilot go` 都只接受完全满足的作业（手动模式 §5.8 照官方自动战斗：缺练度只标出来、不挡，见 #83），搜索绕过 12h 缓存；每关开打前复核活动 key（`current_activity_key()`，和排轮同一来源，见 #80）与实时理智 | `pick_perfect_candidate()` + `_recheck_before_stage()` + `ManualCopilotPathTests` | — |
| 20 | 收掉未打完的一轮必须连续 2 次空快照，收掉了才发一条静默通知；活动结束本身不发（截止提醒见 #81） | `EMPTY_OBSERVATIONS_BEFORE_IDLE` + `test_the_activity_ending_needs_two_empty_snapshots` / `test_retiring_an_unfinished_round_at_the_end_still_says_so` | — |
| 21 | 森空岛失败文案必须带原始错误 | `fetch_roster()` 的 `detail` + `test_link_guidance_keeps_the_original_failure_cause` | — |
| 28 | 排轮前先扣剿灭那份理智；理智未知一律 0；理智成本为 `None` 的条目不入轮 | `sanity_budget()` / `plan_round()` + `CopilotRoundPlanningTests` | — |
| 29 | 「已通关」两条独立判据（记账或 zone 全清）；`zone_fully_cleared()` 与 `zone_progress_warning()` 共用 `stage_zone()` 定位但绝不合并结论，后者永不当闸门 | `stage_zone()` / `zone_fully_cleared()` / `ledger_pending_modes()` + `test_zone_helpers_stay_two_separate_rules` | — |
| 30 | 只有 `won` 才写模式时间戳；突袭失败不算通关；换活动归档不删；种子只在前缀 `SR` 且未种过（`seeded`）时只补空位；同一 `(关, 模式)` 当天失败达上限后当天不再自动排 | `record_copilot_attempt()` / `ensure_ledger()` / `seed_ledger()` / `attempts_today()` / `daily_capped_modes()` + `LedgerTests` / `CopilotDailyAttemptCapTests` | [种子](./incidents/2026-09-09-ledger-seed-skipped.md)、[当日上限](./incidents/2026-09-09-copilot-log-marker-flush.md) |
| 33 | 只有退出码 0 且无失败标记且有 `Copilot Completed` 才算通关，否则 `unknown` 按失败处理；判据输入是「这一关自己的输出」：标记 flush 后按字节偏移切片 | `copilot_outcome()` + `_fight_one()` / `_log_since()` + `CopilotVictoryJudgementTests` / `CopilotLogMarkerTests`（真实子进程共享 fd） | [2026-09-09](./incidents/2026-09-09-copilot-log-marker-flush.md) |
| 34 | 突袭用 `#raid` 后缀，每关先普通后突袭；除 `--raid` 取值外一律用 `split_entry()` 去后缀；`--raid raid` 只挑作业不切难度，`copilot_raid_switch_task` 为空 = 突袭关闭 | `split_entry()` / `make_entry()` / `required_modes()` / `raid_enabled()` + `CopilotModeTests` 等 | [2026-09-09](./incidents/2026-09-09-raid-switch-failed.md) |
| 35 | 一关失败继续下一关，只有 `nav` 失败停整轮；战报逐关列结果；普通没过就跳过同关突袭 | `_batch_run_locked()` + `CopilotBatchExecutionTests` | — |
| 37 | 非当期活动的关只跑上游 `tasks/Stages/<前缀>.json` 有顶层键的；当期活动关只要这期有一个普通关键（锚点）且游戏数据有这关即可（导航见 #57）。都不自写导航、不读不建用户目录，读失败一律视为无键；当官方 MaaCore 尚未发版包含当期 `<前缀>.json` 时，仅允许从上游 `dev-v2` 只读同步原版文件到隔离缓存（经本机 `baseTask` / 模板 / 任务依赖校验），运行时临时挂载 `--user-resource`，官方发版收录后自动退让清理；导航不过去的关只在一览标 ⛔ | `copilot_nav_checker()` / `nav_checker()` / `read_nav_keys()` / `pick_anchor()` / `collect_targets()` / `sync_activity_stage_nav()` / `stage_overlay_config()` + `CopilotTargetSetTests` / `CopilotListPrepTests` / `StageNavOverlayTests` | — |
| 52 | 空 `activity_key` 永不动活动账本，非活动关记 `ledger-standalone.json`；`ledger_path()` 与 `ensure_ledger()` 用同一个 key | `ledger_path()` / `ensure_ledger()` / `_batch_run_locked()` + `LedgerTests` / `CopilotBatchExecutionTests` | [2026-09-09](./incidents/2026-09-09-standalone-ledger.md) |
| 55 | **保留核心**：森空岛读不到不自动排轮；开打前环境故障写 `prefight_error`，按北京日计数达 `auto_copilot_max_prefight_failures_per_day` 当天停排只发一条（理智不够不计）；暂停开关 `copilot/auto_pause.json` 只管 watcher 的轮、不中断正在打的那关；`copilot auto on` 清掉当天停排。**切线后退役**：固定 Discord 按钮 id | `run_once()` / `_count_prefight_failure()` / `_prefight_blocked()` + `PrefightError` + `copilot_auto()` + `ActivityWatchTickTests` / `CopilotAutoPauseCommandTests` | [2026-10-11](./incidents/2026-10-11-yw4-prefight-loop.md) |
| 56 | **完整保留**：森空岛每日体检挂在计划卡后（含无 Discord 独立模式）：每北京日探一次，失败一天最多一条、恢复前天天发，经 `maa_notify.py` 推送；发送失败不记「已查」；体检异常不许拖垮计划卡；`refresh_roster()` 成功就清 `last_error` | `daily_health_check()` / `_skland_health_notice()` + `SklandDailyHealthTests` / `PlanCardNoDiscordTests` | — |
| 57 | 当期活动关的导航只有三小步自写、都只写进 `_isolated_config()` 临时目录：借锚点进活动停在地图上；剧情关挡路点开跳过；EX / S 按 `zoneNameSecond` 找入口（相似度严格高于同活动其它区域名才点）。每步后要认出目标区域关卡代号（`CopilotZoneReady`）才算到位；够不着的关整轮截断（`plan_segments()` / `trim_unreachable()`） | `ActivityNavigator` / `_run_activity_round()` / `plan_segments()` / `zone_button()` + `CopilotListPlanTests` / `CopilotZoneEntryTests` / `CopilotListRoundTests` / `CopilotReachableTargetTests` | — |
| 80 | 当期活动先认游戏数据（ArknightsGameData `activity_table.json`），再退回 MAA 活动缓存、`activity_watch.json`；key 写法和 MAA 的写法（`SideStory「名字」[复刻]`、竖线、关卡前缀）一字不差，换来源不归档账本。游戏数据按上游提交刷新：每小时最多 `git ls-remote` 一次，提交变了才拉；连不上或配了自定义 `gamedata_base_url` 退回 24 小时。选关列表只列 MAA 已能导航的当期关（`copilot_nav_checker()` 放行且在关卡索引里），没适配的一关都不列、也不拿补给关凑数，接口另给 `unadapted` 个数 | `open_activities()` / `activity_entry()` / `_fetch_base()` / `current_activity_key()` / `copilot_card_stages()` / `activity_adaptation()` + `GamedataActivityTests` / `CurrentActivityTests` | 2026-12-02「星星不愿入睡」07:00 开了，MAA 上游半天没收录，抄作业页一直「没有活动」 |
| 81 | 活动截止提醒只按游戏数据里的截止时刻、北京时间 20:00 发：关卡剩 3 天、关卡最后一晚（时效性）、关卡关闭那天（商店开始倒数）、商店最后一晚（时效性）；每期每条只发一次（记在 `activity_watch.json` 的 `reminders`），监控停过几天回来同类只补最近那条；正文列没打完的关，最多 5 个，再多只报个数。活动结束后不再发「活动已结束」，只有真收掉没打完的一轮才发一条静默通知 | `reminder_plan()` / `due_reminder()` / `_deadline_reminders()` / `_go_idle()` + `DeadlineReminderTests` / `test_retiring_an_unfinished_round_at_the_end_still_says_so` | 原来凌晨四点才推「活动已结束」，事后再补没意义 |
| 82 | 当期活动还有关没适配时，活动监控每小时先 `git ls-remote` 看 MaaResource，远端比本地新才拉，只拉 MaaCore + 资源（`run_update(include_cli=False)`，照样持 `run.lock`）；有场次要开（`update_gate()`）、游戏在跑、锁被占就不拉。单次失败不吭声，连续失败满 6 小时同一原因只发一条静默推送。上游每新增一批可导航的关推一次（全部适配说「全部支持」），活动开始时 / 部署时已有的只记基线不推 | `_resource_check()` / `_upstream_tick()` / `_adaptation_push()` + `ResourceCheckTests` / `AdaptationPushTests` | 用户要在自己打完一遍后知道 MAA 什么时候能接手 |
| 83 | 手动模式（§5.8）**不自己走到关卡、不开关游戏**：开打前先核对界面（单份 = `CopilotNavigationReady` + OCR 关卡名；作业表 = OCR 当前页能看到的关卡名），对不上就停，提示「请确认游戏界面是否在…」；作业只挡 `problem`（关卡认不出、下架、内容无效、要求更新的 MAA），缺练度只标出来；仍然不吃药、不碎石、不借助战（#15 的三个开关照样不许出现） | `_manual_run_locked()` / `_manual_pick()` + `ManualWorkerTests` / `ManualFlowTests` | 2026-12-06 用户定 |
| 84 | 手动闸门 `manual_dispatch_blocker()` 是单独一份，不改 `dispatch_blocker()`：要求游戏**开着**；早晚场避让只算没点「跳过」的那一场；04:20–05:00 只在仓库对表开着时避让；worker 锁内再查一次 | `manual_dispatch_blocker()` + `ManualGateTests` | 2026-12-06 用户定 |

`46–50`：原肉鸽的五条，2026-11-06 移除（K16），编号不复用。

## 9. 日常开发流程
测试与静态检查命令见仓库根 `AGENTS.md`。开发副本 `~/Developer/forks/maa-remote-devhome` 的 `scripts` 软链到工作区，对它跑命令必须显式设 `WADOS_MAA_HOME`（否则默认落到线上 `~/.wados-maa`）；两边共用真游戏和 `~/.config/maa-cli`，且守护进程共用 18170 端口（线上在跑时开发副本只能 `--once` / `--no-api`）。

### 单测隔离与离线规则
- **离线 + 零真游戏 + 零线上目录**：每个 `tests/test_*.py` **必须先于任何 `scripts/` 模块 `import _isolation`**（`test_repo_guardrails.py` 强制守门）。`_isolation.py` 通过临时 HOME + `sys.addaudithook` 拦截真实 `.wados-maa`/`.hermes`/`.config/maa-cli`/`Library` 与非回环网络；`_isolation.guard_devices()` 封死 `maa_playcover.{subprocess,socket}`（禁止 `from maa_playcover import ...`）；`_helpers.start_module_patches()` 封死一图流/企鹅/游戏数据/App Store。
- **共享临时 HOME 清理**：新用例状态写进 `tempfile.TemporaryDirectory()` 并 patch 路径常量，`tearDownModule()` 调 `_isolation.assert_shared_home_clean()`。
- **线上契约冒烟**（默认跳过、不进 CI）：`MAA_LIVE_TESTS=1 python3 -m unittest tests.test_copilot -k LiveContract -v`。

### 静态检查（ruff + pyright）
配置在 `maa-remote/pyproject.toml`，范围 `scripts/*.py`、`daemon/*.py`、`deploy.py`、`tests/*.py`、`tools/*.py`，两者均须 0 报错：
- **ruff**（`uvx ruff@0.17.3 check`）：`E4` / `E7` / `E9` + `F` + `BLE`（不开 `E501`）。生产代码 `except Exception` 须写 `# noqa: BLE001 — (a|b|c) <原因>`（(a) 进程顶层兜底；(b) 清理/finally；(c) 尽力而为旁路），禁止裸 `except:` 与 `except BaseException`（`test_repo_guardrails.py` 守门）。
- **pyright**（`uvx pyright@1.1.414`，3.11 basic）：状态文件形状写成 `TypedDict` / `Literal`，但 `load_json()` 仍返回 `Any`，运行时校验不可删；脚本需兼容系统 Python 3.9（运行时类型构造限 `TypedDict`、`Literal`、`cast`）。

### 结构护栏与只读工具
`tests/test_structure.py` + `tests/test_ui_copy.py` + `tests/test_repo_guardrails.py` 守住五层依赖（`tools/structure.py:LAYERS`）、状态文件单写入方、§8 全量有测、圈复杂度 ≤15 / 行数 ≤100 棘轮、UI 禁用词、跨端边界、文档链接与 commit message（`tools/check_commit_msg.py`）。白名单 `tests/structure_baseline.json` **只减不增**；层表和豁免表须用户放行才能改。

```bash
python3 tools/structure.py                                     # 现状与白名单比对
python3 tools/health_report.py --home ~/.wados-maa [--days 30] # 只读健康报告
python3 tools/evidence_pack.py --home ~/.wados-maa <场次id>     # 脱敏打包证据到 ~/Downloads
```

证据包（只读、自动掩码并拒绝输出含明文密钥的 zip）按场次 id（或 `YYYY-MM-DD-am`）收集索引行、`runs/<id>*`、`skip_log.jsonl`、时间窗内的 `asst.log` 与 `debug/` 截图及当前共享状态，并生成 `MANIFEST.md`。

### CI（GitHub Actions）
`.github/workflows/tests.yml`（`macos-latest`）跑 Python 3.11/3.12（双 HOME）单测、`ruff`、`pyright`、`check_commit_msg.py` 与 `swift test --package-path shared`。新用例不得依赖本机 PlayCover / maa-cli。

## 10. 排障：症状 → 看哪里
| 症状 | 先看 |
|---|---|
| 到点没跑 | `launchctl print gui/$(id -u)/io.github.ffkiyo7.wados-maa.daemon`、`daemon/scheduler.json`、`~/.wados-maa/logs/daemon.log`、`schedule show` |
| 不到 1 秒失败、无 `.log` | `config.maa_bin` 或 `verify_game_installed()`（PlayCover MaaTools 未开或端口不一致） |
| 很快报 `ScreencapFailed` / `ConnectFailed` | `BetterDisplay get -nameLike=MAA -connected`；窗口是否被收进侧边栏（§0.5）；`last_run.connect_retries` |
| `ScreencapFailed` + `asst.log` 报 `Broken pipe` / 日志有「游戏中途退出」 | 游戏进程中途退出（#68），查日志里的 PID 与崩溃报告路径（[2026-11-25](./incidents/2026-11-25-now-game-exited.md)） |
| 很快报 `GameOffline`、停在「获取网络配置失败」 | 看 `last_run.offline_retries`、`conf_probe()` 行与 `~/Library/Application Support/sparkle/logs/core-<日期>.log` |
| 战报 ❌ 但任务全 ✅ | 检查 `cleanup_errors`、`home_verify` 或 `inventory_error` |
| 「截图不是游戏主页」 / 主页入口未命中 | 看 `runs/<id>.png` 与 `asst.log`；联动主题改版需截新模板配 `rectMove`（#59，[2026-11-10](./incidents/2026-11-10-sanrio-home-layout-shift.md)）；旧版 MaaCore 导致 `SwitchTheme@ToggleSettingsMenu` 卡 0.7 分需 `maa update`（[2026-11-02](./incidents/2026-11-02-home-theme-template.md)） |
| 截图挂着源石兑换弹窗 | 点击落入顶栏触控区，查 `asst.log` 坐标（[2026-11-05](./incidents/2026-11-05-originite-exchange-popup.md)） |
| 基建停在宿舍锁定干员确认条 | 核对 `profiles/default.toml` 的 `user_resource = true` 与 `~/.config/maa-cli/resource/tasks/tasks.json` |
| 上游更新失败报 `SecureTransport error` | `config/maa-cli/cli.toml` 的 `[resource] backend` 必须是 `"git"`（§11.18） |
| 抄作业报未确认 ❓ 或一直不自动抄 | `copilot/ledger.json`、`activity_watch.json`（`status=blocked` 看 `blocked_reason`）；逐关日志偏移见 §5.5 |
| 森空岛失效 / 练度全判不足 | 本机终端重跑 `maa_skland.py link`；降级到 OperBox 后备时技能/模组 fail-closed（#53） |
| iPhone 连不上 / 收不到 Bark | `curl -k https://127.0.0.1:18170/healthz`、`logs/cloudflared.log`、`daemon/active_tls.json`、`daemon/secrets.json` 与 `POST /api/v1/notify/test` |

现场常用：`cat ~/.wados-maa/state/maa/last_run.json`、`ls -lt ~/.wados-maa/state/maa/runs/ | head`、`tail -100 ~/.wados-maa/state/maa/runs/<run_id>.log`、`tail -50 ~/.wados-maa/logs/daemon.log`。

## 11. 已知坑
编号固定（代码和文档按 `§11.N` 引用）：

1. **需要活跃图形会话和在线 `MAA-Game` 虚拟屏**：注销、切用户、BetterDisplay 未开都会导致截不到图（§0.5）。
2. *（Hermes 时期已退役）* adapter 补丁随旧 Hermes 模式移除。
3. **Beta MaaCore 连战重识别**：有限 `times` 改倍率偶发多起一批，生产用 `fight_times=2147483647` + `series=0` 规避。
4. *（模拟器时期已退役）* ADB 路径空格见 [2026-11-03](./incidents/2026-11-03-adb-landship-path.md)。
5. **macOS 上 maa-cli 默认配置目录在 `~/Library/Application Support/com.loong.maa/config`**：所有 `maa` 子进程必须经 `maa_subprocess_env()` 显式注入 `MAA_CONFIG_DIR`（#11）。
6. *（Discord 时期已退役）* 子区删除权限。
7. **MaaCore 资源目录与配置目录分离**：资源在 `~/Library/Application Support/com.loong.maa/resource`，与 `MAA_CONFIG_DIR` 无关。
8. **maa-cli 任务文件使用 `[[tasks]]` 数组**（非 `[tasks.X]` map）。
9. **日常 `maa run` 剔除代理、`maa update` 必须保留代理**：[2026-08-16](./incidents/2026-08-16-maa-update-without-proxy.md)。
10. **抄作业接管弹窗与剧情跳过**：MaaCore 不处理接管弹窗且跳过模板失配，均由看门狗 OCR 点击处理（§5.5）。
11. **MAA 未写导航定义的活动关**：上游只写部分推荐关，不自写导航定义；`MaaResource` 排除了 `tasks/Stages/`，当期导航若已合入上游 `dev-v2` 但尚未发版，由 `sync_activity_stage_nav()` 只读同步原版文件到隔离缓存并校验依赖，官方发版后自动退让；仍未合入的走手动抄作业（#37/#57）。
12. *（模拟器时期已退役）* 见 [2026-08-04](./incidents/2026-08-04-bluestacks-cleanup-wiped.md)。
13. **代理指挥失误报成「掉落理智」且 Fight 仍判 Completed**，`Fight <关> N times` 为发起批次数（§4 恢复策略，[2026-08-07](./incidents/2026-08-07-proxy-failure-sanity-refund.md)、[2026-09-09](./incidents/2026-09-09-am-fight-dry-fallback.md)）。
14. *（模拟器时期已退役）* MaaTouch 握手超时见 [2026-08-08](./incidents/2026-08-08-maatouch-sigsegv.md)。
15. *（模拟器时期已退役）* 见 [2026-08-26](./incidents/2026-08-26-bluestacks-upgrade-popup.md)。
16. **MaaCore 与 MaaResource 必须同步更新**：Core 成功后紧接 `maa hot-update`，半更新状态由 `hard_block()` 拦截（#60，[2026-08-26](./incidents/2026-08-26-maaresource-out-of-sync.md)）。
17. *（Hermes 时期已退役）* config.yaml 锚点与折行见 [2026-09-03](./incidents/2026-09-03-config-yaml-anchor-cron-8h.md)、[2026-09-09](./incidents/2026-09-09-config-yaml-folded-prompt.md)。
18. **`maa hot-update` 的 libgit2 后端无视代理**：`config/maa-cli/cli.toml` 的 `[resource] backend` 必须为 `"git"`（[2026-09-07](./incidents/2026-09-07-hot-update-libgit2-proxy.md)）。


## 12. 外部消费者契约（Mac App）
Mac App（同仓库 `gui/`）**只通过下面这些东西**和 maa-remote 打交道；iPhone App 走 §13 的 HTTP API，API 又是把同一套命令和状态文件包了一层。这里列出的字段、路径、命令和格式改了，两个 App 都可能坏：要改，就在同一个提交里改后端、`shared/` 和 App，并一起验证。

### 12.1 怎么调
- **入口**：`python3 $WADOS_MAA_HOME/scripts/maa_action.py <命令…>`（Mac App 同时设 `WADOS_MAA_HOME` 和 `HERMES_HOME`）。stdout 是一行回执 JSON（#67）：

  | 字段 | 含义 |
  |---|---|
  | `ok` | 成没成，含义不变 |
  | `code` | 稳定的短码（小写加下划线），给程序判断；GUI 要分支就比它，不比对 `message` 的措辞。没细分的旧命令是 `ok` / `failed`，进程顶层异常是 `error` |
  | `message` | 给玩家看的一句话，不超过 7900 字节，GUI 原样显示；不写异常、路径、命令名（`test_ui_copy` 守着） |
  | `detail` | 可选：给开发者的原始信息（异常文本、路径、`schedule` 的对齐细节、`upstream status` 的版本摘要）。GUI 不显示，只记进「复制诊断信息」；GUI 以外的调用方（`MAA_ACTION_SOURCE` 不是 `gui`）会在 `message` 末尾另起一行看到它 |
  | `data` | 只有 GUI 专用命令有（对象） |

  GUI 现在按码分支的：`run local` 的 `session_soon`（早晚场就要开始，可 `--force`）。其余常见码：`busy`（游戏正被占用）、`blocked`（抄作业闸门）、`update_blocked`、`not_installed`、`not_ready`、`bad_stage` / `bad_phase` / `bad_value` / `bad_args`、`preview_expired`、`roster_failed`、`cannot_reach`、`not_running` / `not_cancelable` / `already_finished`；成功码按命令（`stage_set`、`run_started`、`copilot_started`、`config_saved`、`schedule_saved`…），以 `maa_action.py` 里 `done()` / `refuse()` 的第一个参数为准。旧的 `data.blocked`（`locked` / `blackout`）照旧保留。
- **环境变量**：
  - `WADOS_MAA_HOME`（优先）→ `HERMES_HOME` → `~/.wados-maa`：运行数据根目录（开发期指向 `devhome` 副本）；
  - `MAA_ACTION_SOURCE=gui|ios`：原生 App 来源，改动记为 `gui` / `ios` 且 `emit()` 不把 `detail` 拼进 `message`；不传记为 `discord`；
  - PATH 至少要有 `/opt/homebrew/bin`（脚本也会自己补）。
- **GUI 专用命令**（`maa_action.dispatch_gui()`）**不进 Discord 的登记表，也不写进技能**。从 Discord 那条路（`dispatch()`）调它们一律返回失败。

| 命令 | 作用 | `data` |
|---|---|---|
| `config get` | 可改的配置项和当前值。`label` / `group` / `help` 原样上界面，按 REVIEW §3.5 词表写（`test_ui_copy` 扫）；`label` 末尾的括号是单位。分组：早晚场 / 日常 / 自动定关 / 抄作业 / 森空岛 / 运行，GUI「高级」按分组名排，改名两边一起改 | `fields`（`key` / `group` / `label` / `kind` / `default` / 范围）、`groups`、`values`、`meta` |
| `config set <键> <JSON>` / `config patch <JSON 对象>` | 改配置。按 `maa_settings.FIELDS` 白名单校验；`patch` 要么全改、要么全不改 | 同 `config get` |
| `defaults show` / `defaults set stage <关>` / `defaults set task <名> on\|off` | 持久默认值 | `defaults.json` 的内容 |
| `schedule show` / `set <am\|pm> <HH:MM>` / `enable <am\|pm\|depot>` / `disable <am\|pm\|depot>` / `depot on\|off` / `sync` | 早晚场时间、仓库对表开关与内置调度器热重载（不再调 `hermes cron`） | `maa_schedule.schedule_report()` |
| `run choices` | 一键长草页的选项：关卡（和选关卡同源 `_stage_choices()`）、环节开关、锁 / 定时场优先的现状 | `choices`、`switches`、`task_names`、`busy`、`blackout`；`activity`：此刻开放的活动（`maa_plan_card.current_activity()`，和抄作业认同一期，游戏数据优先）`{name, start_at, end_at, reward_end_at, stages}`，时间是北京时间 ISO，`end_at` 是关卡截止、`reward_end_at` 是商店截止（只有 MaaCore 缓存时为 `null`），`stages` 是 MaaCore 缓存里同一期排前三的活动关（首页前置用，MAA 没收录时为空），没有活动是 `null` |
| `copilot stages` | 自动抄作业的关卡列表（和抄作业卡同源 `copilot_card_stages()`），只读本地。「已通」和 watcher 同一把尺子：记账，或森空岛区域进度按游戏数据的区域链精确到关（`maa_gamedata.skland_cleared()`，只算普通，森空岛不分突袭） | `stages`（每行 `stage` / `code` / `nav` / `reason` / `status` / `status_text` / `ledger_cleared`：本地记账里有通关记录，可撤销）、`in_activity`；当期活动只列 MAA 已能导航的关（#80），`unadapted` 是当期还没适配的关数（不在活动里是 0）。`in_activity` 为 true、`stages` 为空 = 活动开了但 MAA 一关都还没适配 |
| `run local <关> <开关 JSON> [--force]` | 本机手动场：`--force` 只解除「定时场优先」，不解锁 | `token` 等 |
| `plan today` | 今天早场、晚场各打算做什么。只读本地（不联网、不重算自动定关、不写盘），首页场卡用 | `date`；`sessions[]`（按 am、pm）：`phase` / `name` / `time` / `enabled`（`session_schedule`）、`stage`、`stage_source`（`auto` / `discord` / 空 = 默认关）、`skip`、`tasks`（`effective_plan()` 的环节开关，`plan fight off` 后 `fight` 为假）、`drops`（`[{item_id, name, count}]`，自动定关的刷够即停上限，物品名读不出来就是 itemId）、`fallback_stage`、`source` / `updated_at`（这场覆盖最后是谁改的）、`choices`（可换的关，和计划卡下拉同源 `_stage_choices()`）；`task_names`；`annihilation`：本周剿灭进度 `{current, total, synced_at, done_today}`（`maa_daily.annihilation_status()`，森空岛 + 自己的帐，`synced_at` 是森空岛同步时间、没有时空串），读不到时 `null` |
| `plan refresh-card <场>` | 让 Discord 上的计划卡跟着刷新 | — |
| `copilot preview <关>` / `copilot go <token> [作业 id]` | 抄作业：先预览、再确认（K13）。`go` 只接受完全满足的候选，并且要过 `dispatch_blocker()` | 候选列表（带 `perfect`）、`best_id`、`token` |
| `copilot manual parse <代码>` / `copilot manual match` / `copilot manual start <token> <选项> [作业 id…]` | 手动抄作业（§5.8）：粘贴作业代码或匹配本期作业集 → 勾选 → 开打；`start` 过 `manual_dispatch_blocker()`，要求游戏开着 | `token`、`options[]`（`key`、`kind`、`title`、`set`、`screen`、`jobs[]`、`selected`）、`notes`、`blocker`；`start` 回 `token`、`stages` |
| `upstream status [--online]` | 上游状态，默认离线、< 2 秒 | 见 12.3 |
| `upstream update` | 过闸门后派一个 worker，立即返回；GUI 每 2 秒轮询 `upstream status`，直到 `running` 变成 false | `started`，或 `blocked` |

**GUI 也用的通用命令**（在 `dispatch()` 里，Discord 和 GUI 走同一个入口，回执没有 `data`）：

- `plan set-stage <关> <场>` / `plan skip-today on|off <场>` / `plan fight on|off <场>`：首页场卡的换关、跳过 / 恢复、「刷理智」开关，点了就生效。成功时 GUI 不显示 `message`、重读 `plan today`；失败原样显示 `message`。带 `MAA_ACTION_SOURCE=gui` 时 `_save_override()` 会在脱离会话的子进程里调 `plan refresh-card`，Discord 上的计划卡跟着变。改计划不动游戏、不持锁；那一场开跑后改的不影响它（#10），所以 GUI 在那一场今天已开始后不再给改。
- `plan auto-stage <场>`（GUI 专用，`dispatch_gui`）：场卡下拉里的「自动选关」。马上按材料缺口算一次（`current_farming_result()` + `apply_auto_stage(force=True)`），把这一场的关写成 `stage_source = auto`（带 `farming_drops` / 后备关），用户之前手动选的关也让出来，之后建卡时自动定关可以继续改它。算不出来回 `auto_unavailable`、不动原来的关。`data = {"stage": 定下的关}`。
- `copilot auto on|off`：抄作业页「规则」弹窗顶上的「自动抄作业」开关（§5.5、#55），和 Discord 的暂停 / 恢复按钮同一个命令。GUI 显示的开关状态读 `copilot/auto_pause.json` 的 `paused`（文件不在 = 没暂停），点了调命令再重读；`by` 记谁改的（`MAA_ACTION_SOURCE`，GUI 是 `gui`）。暂停时这一关打完才停，回执里会说。
- `copilot mark-cleared <关> all` / `copilot unmark <关>`：抄作业页右栏的「我打过了」（普通 + 突袭都记上）/「撤销通关记录」（`ledger_cleared` 为真才显示），只改本地记账，做完 GUI 重读 `copilot stages`。
- `run cancel`：状态条的「停止」在 `run.lock` 持有者是 `daily` / `copilot` 时先弹确认、再调它，然后刷新状态；被停的那一场写 `last_run.status = cancelled`（#64）。

实现细节：`run local` 不发选关卡，关卡白名单 → 开关校验（`fight/infrast/recruit/mall/award/annihilation`，只认真布尔，五项全关拒绝）→ 锁 → 拒绝窗（`--force` 只跳过这一条，锁冲突永远不能强行）→ 预检 → 收掉 Discord 上没选的选关卡（`superseded`）→ 写 `manual_run.json`（`dispatched` + `tasks` / `annihilation` / `source` / `forced`）→ `Popen maa_daily.py now <token>`；`maa_daily.apply_local_switches()` 只把开关叠到这一场，不进 `plan.json`（M4）。`copilot preview` 要 5～20 秒、不走 Discord 的 20 秒路径（#6）：持 `copilot_search.lock`、森空岛刷新失败直接报错、绕过 12h 缓存搜全部候选，返回每份是否完全满足（`maa_copilot.is_perfect()`，与 `pick_perfect_candidate()` 同一判据）、缺什么，自动选中第一份完全满足的，存 `copilot/previews/<token>.json`（30 分钟，不在 `searches/` 下）。`copilot go` 被挡什么都不写，否则发「已排程」卡 → 写 `searches/<新 token>.json` 为 `queued` → `dispatch_batch()`；同一次预览只能派一次。

### 12.2 锁
- **路径**：`$WADOS_MAA_HOME/state/maa/run.lock`，用 `flock(LOCK_EX | LOCK_NB)`。GUI 只读它看谁在用游戏，自己不抢（2026-11-09 起 GUI 是纯前端，动游戏都走 maa-remote 的命令）。
- **持有者标记**（K15）：拿到锁后，把锁文件内容整个换成一行 JSON：`{"holder": 种类, "detail": 补充, "pid": 进程号, "since": ISO 时间, "run_id": 唯一场次ID}`。放锁前清空。
  - 种类：`daily` / `copilot` / `depot` / `update`。`gui` 是旧版 GUI 在进程内跑上游功能时写的，现在没有来源；`LOCK_HOLDER_LABELS` 里留着只为兼容。
  - 标记只在锁**确实被占着**时可信（`maa_common.run_lock_holder()`）。
- 日常发现持有者是 `update` 时会等它跑完（K17）。是别的持有者就按锁冲突上报（#23），消息里写明是谁。

### 12.3 状态文件（GUI 只读）
所有文件都带 `schema_version`。GUI 读到比自己认识的更高的版本，就只读不写，并给出提示。

| 文件 | GUI 用到的字段 |
|---|---|
| `config.json` | `session_schedule`、`config_meta`、`maa_core_version` / `maa_cli_version`，以及 `config get` 列出的键 |
| `last_run.json` | `status`、`phase`（`am` / `pm` / `now` / `copilot-<token>`）、`started_at` / `finished_at`、`summary`、`plan.stage` / `plan.tasks`（日常）、`stage`（抄作业）、`resource_update_*`、`log`（本场 maa-cli 日志的绝对路径。日常、手动场、抄作业**开跑那一笔就写上**，运行中逐行追加，GUI 只读新增部分、按 `<Task> Start` 显示当前阶段；文件可能还没建，或者在 maa run 开写前仍是同名旧场的内容——修改时间早于 `started_at` 的当没有，文件变短就从头读）。新一场开跑时只属于上一场的字段会被整批删掉（§6 `new_run`），读不到就当没有；判成败只看 `status`（`running` / `success` / `failed` / `skipped` / `cancelled`），不要读 `ok`。`thread_id` 可能是 `null`（Discord 不可用，#63），`report` 是本场战报文件 `runs/<场>-report.json` 的路径（日常才有）；`progress` 是本场进度文件的路径（日常开跑那一笔就写上；没有这个键 = 旧版 maa-remote 或抄作业，GUI 退回解析 `log`） |
| `runs/<场>.progress.json` | 见下表。GUI 正在跑时每秒读一次（`state/maa/` 的目录监听收不到 `runs/` 里的改动），跑完再读一次终态 |
| `runs/index.jsonl` | 场次索引，见下表。GUI 每次重读状态（`last_run.json` 一变）时整份读一遍，首页「最近几场」和「近 N 场成功」用它；文件不在或一行都读不出来就退回只显示 `last_run.json` 那一场 |
| `copilot/auto_pause.json` | `paused`（自动抄作业是否暂停）。`state/maa/` 的目录监听收不到子目录的改动，GUI 靠重读状态时顺带读它（60 秒兜底轮询） |
| `plan.json` / `defaults.json` | 本场关卡、跳过；默认关和默认任务 |
| `upstream.json` | 见下表 |

`progress.json` 的字段（#65：只增不改语义；原子写，读到半个文件不会发生）：

| 字段 | 含义 |
|---|---|
| `schema_version` | 现在是 1 |
| `kind` | `daily`；以后抄作业写 `copilot`（`steps` 换成一关一格，其余字段不变） |
| `phase` / `started_at` | 和 `last_run.json` 同一场；`started_at` 对不上就是同名旧场的文件，当没有 |
| `updated_at` | 最近一次写的时间 |
| `status` | `running` / `success` / `failed` / `cancelled` / `skipped` |
| `current` | 正在做的那一步的 `key`；没有或已结束是 `null` |
| `steps[]` | 固定 7 格、按执行顺序：`{key, label, state, started_at, finished_at}`。`key` ∈ `startup` / `annihilation` / `fight` / `infrast` / `recruit` / `mall` / `award`，`label` 是界面用词（启动游戏、剿灭、刷理智、基建、公招、商店、领奖）。`state` ∈ `pending` / `running` / `done` / `failed` / `skipped`：计划里没有的事一开始就是 `skipped`，结束时没轮到的也记 `skipped`。`fight` 合并两个刷理智块和后备关补跑 |
| `fight` | `{done, estimate, sanity, ap_cost, drops}`：已打把数；估计总把数（`done + 当前理智 ÷ ap_cost`，刷完后等于 `done`，算不出是 `null`）；`sanity` = `{current, max}` 或 `null`；`ap_cost` 每把理智或 `null`；`drops` = `[{name, count}]`，不含返还的理智 |
| `notes[]` | `{at, text}`，按时间追加：重试、重启、摆窗、补跑、改刷后备关、台前调度、超时、停下。`text` 是给玩家看的一句话，原样显示 |
| `eta` | 预计结束时间（ISO）。按 `runs/` 下最近 20 份旧进度文件里每步耗时的中位数推；还没做的步里有一步没历史就是 `null`；结束后是 `null` |

样例：`maa-remote/tests/fixtures/progress_sample.json`（`test_sample_fixture_matches_what_we_write` 守着字段集）。

ETA 仍按旧进度文件里**每一步**的耗时推：`index.jsonl` 只有整场耗时，换过去反而估不准，所以没改。

`runs/index.jsonl`（#66）：每场结束追加一行 JSON，最旧的在前（守护进程补记的错过行按发现的时刻追加，所以可能排在更晚的场后面，按 `started_at` 排）；部署后从零开始积累，不回填旧场。写的时候持 `runs/index.lock`、一行一次 `O_APPEND`，所以读者要么看到整行、要么没有这行；但还是要**逐行解析、跳过解析不了的行**（例如手动改坏的）和 `schema_version` 比自己认识的高的行。行数超过 600 时裁到最近 500 行。正在跑的那一场还没有这一行，看 `last_run.json`。

| 字段 | 含义 |
|---|---|
| `schema_version` | 现在是 1 |
| `id` | `<日期>-<phase>-<HHMMSS>`（开始时间），同一天多次手动场也不重 |
| `kind` | `daily` / `copilot` |
| `phase` | 和 `last_run.json` 同一套：`am` / `pm` / `now`（手动日常）/ `copilot-<token>` |
| `stage` | 日常：本场要刷的关（不刷理智是空串）；抄作业：这一轮的第一关 |
| `started_at` / `finished_at` / `duration_seconds` | 起止时间（ISO）和整场耗时（秒） |
| `status` | `success` / `failed` / `cancelled` / `skipped`。成功率只算 `success` 和 `failed` |
| `failure` | 只在 `failed` 时有值，按先后取第一条（`daily_verdict()`，#76）：日常 `startup`（游戏没打开）/ `upstream`（上游状态不对，没开游戏）/ `client_outdated`（游戏弹出客户端版本已过时，或开跑前被确认过时挡住，#78）/ `offline` / `game_exited`（游戏中途退出，重开后没能跑完）/ `screen_lost` / `timeout` / `proxy` / `task_failed`（定位得到没做完的任务块）/ `hot_update`（热更新服务器连不上，一个任务都没开始，#77）/ `unknown`（返回码非零却没有一个任务块报错，或别的都不沾）/ `not_home` / `cleanup` / `inventory`；抄作业 `prefight` / `stopped` / `cleanup` / `stage_failed`。没开跑的定时场（#74）：`missed`（到点没触发：守护进程没在跑、机器睡眠、进了下一场保护窗）/ `lock_conflict`（`run.lock` 被别的任务占着）/ `plan_card`（同场计划卡一直没跑完）/ `crashed`（日常进程出错退出）；守护进程硬超时强杀、没留下行的也记 `timeout` |
| `detail` | 给人看的一句原因，只在有的时候写：没开跑的行（上面五种），例如「抄作业·OS-EX-1（自 21:40）一直占着游戏，本场没有开跑；已错过超过 2 小时，不补跑」、异常原文；开跑后失败的日常行，由 `evidence` 拼成，例如「任务块没做完；任务块「启动国服」；[启动国服] 22:00:53 - 22:02:12 (1m 18s) Error；没做完的还有：刷理智、基建换班…；返回码 1」；计划里跳过的行写何时由哪个入口设的（#75）；你在玩跳过的行写探测结果 |
| `evidence` | 只在开跑后失败的日常行（含 `upstream`）有：判成这个 `failure` 所依据的证据 `{block, line, return_code}`（#76）。`block` 是任务块名（maa-cli 收尾汇总的 `[名字]`，如「刷理智」；没有汇总时是 MaaCore 任务类型如 `Fight`；整场性质的判据如 `startup` / `screen_lost` / `not_home` 是 `null`），`line` 是判它的那一行原文（汇总结果行、返还理智的掉落行、我们写的放弃 / 超时说明、异常原文、主页 OCR 结果；≤300 字），`return_code` 是本场返回码（`upstream` 是 `null`）。`task_failed` 另带 `blocks`：所有没做完（Error / Stopped / Unfinished）的块，顺序同任务链；同一块重开、接着跑、补跑时哪一趟做完就不算 |
| `plan_card` | 早晚场日常才有：守护进程在 `daemon/scheduler.json` 里记下的当天同场计划卡结果 `ok` / `failed` / `missed`，读不到（开发副本、终端直接跑、当天没有记录）是 `null`。计划卡出错时日常照跑，靠它分辨「跑法异常」是不是计划卡带来的（没算自动定关、没跟上游更新）。手动场和旧行没有这个键 |
| `recorded_at` | 只在守护进程补记的行有：补记的时刻。这种行的 `started_at` 是计划时刻（错过）或派发时刻（进程退出却没留行），从没开跑的 `finished_at` / `duration_seconds` 是 `null`，`stage` 是空串，计数都是 `null` |
| `skip_reason` | 只在 `skipped` 时有值：`plan`（计划里跳过）/ `game_busy`（你在玩） |
| `skip_change` | 只在 `skip_reason = plan` 的行有：本场最后一次「设为跳过」的操作记录 `{at, entry}`（`entry` 是 `gui` Mac App / `ios` iOS App 经 HTTPS API / `terminal` 终端 / `discord`），在 `state/maa/skip_log.jsonl` 里按「日期 + 场次」找；找不到（记录上线前设的、记录没写成）是 `null`（#75） |
| `retries` / `restarts` / `window_fixes` | 日常：拿不到画面重开 maa run 的次数 / 没登录上重启游戏的次数 / 画面丢了把窗口摆回来的次数；停在主流程外的那种停下、没开跑的场是 `null`。抄作业没有这些计数，都是 `null` |
| `game_exits` | 日常：游戏中途退出、被停掉 maa run 的次数（#68）；跳过的场和抄作业是 `null`，旧行没有这个字段 |
| `rescue` | 日常：`salvage`（代理失误后补跑基建等；熔断后又改刷了后备关也记这个）/ `fallback`（只改刷了后备关）/ `null` |
| `fights` | 日常：每块跑过的刷理智 `[{stage, times, wiped}]`，顺序同任务链（`刷理智`、`刷理智·续` / 后备关补跑）；`times` 是真打成的次数，`wiped` = 代理指挥失误、一次没打成。没开打的场是 `[]`，抄作业和旧行没有这个字段。「代理失误暂停自动选」只认它（#70） |
| `unindexed_drops` | 日常：item_index 里查不到、没记进库存估算的掉落 `{名字: 数量}`，例如 `{"Unknown": 1}`；不算失败（#73）。只在有的时候写，没有这个键就是全记上了（或没掉落） |
| `won` / `total` | 只有抄作业：通过几项 / 一共几项 |
| `report` / `progress` / `log` | 战报文件、进度文件、maa-cli 日志的路径（没有就是 `null`；抄作业另有 `snapshot`）。日常的 `log` 只在写行时文件真的在才写路径：跳过、你在玩、上游拒跑、开游戏前出错的场没有日志，是 `null` |

`upstream.json` 的字段：

| 字段 | 含义 |
|---|---|
| `state` | `running` / `done`。被跳过的那次不改它，只写 `last_skip` |
| `source` | `plan_card` / `gui` / `manual` |
| `ok` | 本次是否成功 |
| `started_at` / `finished_at` | 起止时间 |
| `last_success_at` | 最近一次成功的时间 |
| `steps.{cli,core,hot}.{ok,changed,detail}` | 每一步的结果 |
| `core_changed` / `hot_ok` | Core 有没有换、MaaResource 有没有跟上 |
| `cli_*` / `core_*` / `resource_head_*` | 前后版本 |
| `summary` / `detail` | 给人看的摘要和细节 |

`upstream status` 的 `data` 字段：

| 字段 | 含义 |
|---|---|
| `verdict` | `ok` / `stale` / `blocked` / `running` |
| `block_reason` | 被挡的原因 |
| `pinned.{ok,problems}` | `cli.toml` 的钉住项是否完好 |
| `consistent.{ok,reason}` | 上次更新是否自洽 |
| `fresh` | 本游戏日（北京时间 04:00 之后）是否成功更新过（K18） |
| `game_day_start` / `last_success_at` | 本游戏日的起点，最近一次成功的时间 |
| `lock.{held,holder,text}` | 锁有没有被占、被谁占 |
| `versions` | `maa_cli`、`maa_core`、`maa_core_recorded`、`resource_last_updated`、`maa_resource_head`、`beta_core_latest`、`beta_core_checked_at` |
| `update_blocked` | 现在为什么不能点「更新」 |
| `last` | `upstream.json` 原文 |
| `online` | 带 `--online` 时才有：`maa_cli_latest`、`maa_resource_remote_head`、`*_outdated`、`errors` |

### 12.4 GUI 自己要守的
- **不碎石、不吃药、不借助战**。`config get` 里本来就没有这几项（`SettingsTableTests` 守着）。
- **日常和抄作业只走 maa-remote 子进程**，GUI 不自己拼 maa-cli 的任务。
- **更新只调 `upstream update`**。GUI 自己不跑 brew / git / 下载。

## 13. 守护进程与 HTTP API（iPhone App）
`maa_daemon.py` 是唯一常驻进程，由 LaunchAgent `io.github.ffkiyo7.wados-maa.daemon` 经 `wados-maa-launcher` 拉起（`KeepAlive`）。配置在 `daemon/daemon.json`，密钥在 `daemon/secrets.json`（§6）。接口以 `maa_api.py` 为准，速查见 §13.3。

### 13.1 调度器
- 6 条任务、北京时间：`plan_card_am` / `daily_am` / `plan_card_pm` / `daily_pm`（场前 10 分钟和开跑时刻，跟 `session_schedule`）、`depot`（04:30，`depot_enabled`）、`activity_watch`（每 15 分钟整刻）。
- 错过的一次性槽位，同一北京自然日、2 小时内、且不在另一场的 `manual_run_blackout_minutes` 保护窗里才补跑；同场先计划卡后日常。`activity_watch` 只跑当前槽位。
- 一次性槽位一天只派发一次：`last_slot` 落在当天、且 `last_status` 不是 `missed`，就不再派发，也不改写成 `missed`，所以当天跑过之后改场次时间不会重跑；当天错过的那场改到更晚照常跑。`next_run_for()` 用同一条规则（`dispatched_today()`），今天已跑过就显示明天。不要在 `maa_action` 里迁移 `last_slot`：守护进程下一拍会用内存状态盖回去。
- 日常（含手动 `now`）1 小时硬超时：先只给 `maa_daily` 发 `SIGINT` 走 #64 的收尾（它自己收掉 maa-cli），90 秒后才对整个进程组 `SIGKILL`（`os.killpg`；子进程 `start_new_session=True`，`maa_daily` 是组长，maa-cli 在同组，免得它在 `run.lock` 释放后继续动游戏）；抄作业不设超时。防重入看 `run.lock` / `activity_watch.lock`。
- 每个开着的定时场在 `runs/index.jsonl` 有且只有一行（#74）：判错过时按挡住它的原因补一行（`missed` / `lock_conflict` / `plan_card`），过了当天才发现的最多回看 7 天补 `missed`，日常非零退出却没留下行的补 `crashed` / `timeout`；写之前都按「日期 + 场次」查索引。等锁、等计划卡时 `scheduler.json` 里那条任务记 `waiting_slot` / `waiting_on` / `waiting_detail`，关着的那天记 `accounted_through`。
- `SIGHUP` 或 `daemon/reload.flag` 热重载；`maa_schedule.py` 改完时间会自动发。状态写 `daemon/scheduler.json`，`schedule show` 读它。
- 调试：`--once` 只走一个 tick，`--no-api` 只跑调度器不起 API。

### 13.2 传输与鉴权
- HTTPS 监听 `api_host:api_port`（线上 `0.0.0.0:18170`），自签 ECDSA P-256 证书在 `daemon/tls/`。TLS 握手放到工作线程里做、带短超时，慢速半开连接不会卡住别的请求。
- 来源 IP 白名单 `allowed_cidrs`（默认本机和 `192.168.50.0/24`）。Cloudflare Tunnel（`maa.luxraykit.com`）从本机 cloudflared 进来，所以也放行。
- iPhone 按 SPKI SHA-256 固定证书，App 里可存一个备用指纹。轮换：`daemon/rotate_tls.py --stage` 先出 `tls/cert.next.pem`；快照的 `tls.next_spki_sha256` 会带上它的指纹，App 下次读快照时自动记成备指纹（也可手填）。之后 `--activate` 换证书并重载 daemon 和 cloudflared，App 看到正在服务的指纹等于备指纹就把它提升为主指纹。守护进程每天巡检证书，剩 `tls_warn_days` 天时发 Bark 告警（`id=tls-cert`）。
- Bearer Token 分两种，`secrets.json` 只存 SHA-256：`full` 能调全部 `/api/v1/*`；`resign_only` 只能调 `POST /api/v1/ios/resign`，别的一律 403。`GET /healthz`、`GET /rescue`（应急停止页）、`GET /icon.png`（Bark 推送头像，`daemon.json` 的 `bark_icon_url` 指向它）免鉴权。
- 首次配对：`daemon/init_daemon.py` 在终端打印二维码（局域网地址、远程地址、SPKI 指纹、`full` Token）。Token 明文只在这时出现一次，`secrets.json` 里只有哈希。

### 13.3 接口
回执和 §12.1 一样是 `{ok, code, message, detail?, data?}`。写操作一律转成受控 argv 调 `maa_action.py`，注入 `MAA_ACTION_SOURCE=ios`。

| 方法与路径 | 对应 |
|---|---|
| `GET /api/v1/snapshot` | 首屏聚合：锁、`last_run`、进度、今天两场、时间表、上游、自动抄作业开关、活动、调度器、续签、理智、推送、`tls`（在服务的指纹和到期、预生成的下一张指纹） |
| `GET /api/v1/events` | SSE：`progress` / `lock` / `last_run` / `today_plan` / `schedule` / `upstream` / `resign`，`sse_keepalive_seconds`（25）秒一次心跳，防 Cloudflare 100 秒断连 |
| `GET /api/v1/choices`、`/copilot/stages`、`/config`、`/defaults` | `run choices`、`copilot stages`、`config get`、`defaults show` 的 `data` |
| `GET /api/v1/history?limit&offset&kind` | 倒序读 `runs/index.jsonl` |
| `GET /api/v1/runs/<run_id>/{report,screenshot,log}` | 战报、截图（`?thumb=1` 出 JPEG 缩略图）、日志尾部（`?tail=200`）；按 `resolve_run_artifact()` 兼容旧命名 |
| `POST /api/v1/plan/{stage,skip,fight}` | `plan set-stage` / `plan auto-stage`、`plan skip-today`、`plan fight` |
| `POST /api/v1/run/local`、`/run/cancel` | `run local`；`run cancel --run-id`（body 必须带 `run_id`，对不上回 `run_changed`） |
| `POST /api/v1/copilot/preview`、`DELETE /api/v1/copilot/preview/<request_id>` | `copilot preview`，App 自带 `request_id`，可中途取消搜索子进程 |
| `POST /api/v1/copilot/{go,auto,mark}` | `copilot go`、`copilot auto`、`copilot mark-cleared` / `unmark` |
| `POST /api/v1/copilot/manual/{parse,match,start}` | `copilot manual *`（§5.8）：`parse` body `{code}`（≤ 64 字）；`match` 子进程限 90 秒；`start` body `{token, option, job_ids?}`（token 12 位 hex，job_ids 只收正整数、最多 40 个） |
| `POST /api/v1/schedule`、`/defaults`、`/config` | `schedule *`、`defaults set *`、`config set` / `patch` |
| `POST /api/v1/upstream/update`、`/notify/test` | `upstream update`；发一条 Bark 测试推送 |
| `POST /api/v1/sanity/refresh` | `skland refresh`：按森空岛重读理智，60 秒内读过就直接用缓存（回 `sanity_fresh`），读到新值回 `sanity_refreshed`；没绑森空岛回 `skland_unlinked`。不推 SSE，App 收到 `sanity_refreshed` 后自己重拉快照。今天页进理智页和下拉都会调 |
| `POST /api/v1/ios/resign[?if_due=1]` | 无线续签（§13.4）：没配 UDID 回 501 `not_configured`；带 `if_due` 且没到窗口回 200 `not_due`；正在续签、正在跑游戏回 409 `running` / `run_locked`；否则后台拉起 `maa_ios_resign.py run` 回 202 `started`。`full` Token 记为 App 触发，`resign_only` 记为快捷指令 |

### 13.4 iOS 无线续签（`maa_ios_resign.py`）
免费 Apple ID 的描述文件 7 天过期。状态在 `daemon/resign.json`：`last_signed_at`、`expiration_date`、`status`（`ok` / `due` / `running` / `failed`，快照里按锁现算）、`last_attempt_at`、`last_result`（`ok` / `skipped` / `failed`）、`last_error`、`last_probe_detail`、`log_summary`、`log_path`。

- **窗口**：距上次签名满 120 小时，或离 `ExpirationDate` 不足 48 小时。第一次没有 `resign.json` 时按本机缓存里本 App 最新的描述文件补一份。
- **自动**：守护进程每拍看一眼，在窗口内每 25 分钟拉起一次 `maa_ios_resign.py auto`（脱离会话的子进程）。四个守卫依次是：App 2 分钟内有 `full` Token 请求或开着 SSE（`--app-active`）、`run.lock` 被占、手机不在局域网（`ios_device_lan_ip` ping 不通且 62078 端口连不上）、`devicectl` 找不到 `ios_device_udid`。不满足就记 `last_probe_detail`，不打扰。
- **执行**：持 `daemon/resign.lock`；构建源固定 `~/Developer/wados-maa-deploy`，必须停在 `main` 且 `ios/`、`shared/` 没有未提交改动；先把 `~/Library/Developer/Xcode/UserData/Provisioning Profiles/` 里本 App 的描述文件挪到 `logs/ios-resign/profiles-backup/`（不挪 Xcode 会复用旧文件，S0-1），再 `xcodebuild -allowProvisioningUpdates DEVELOPMENT_TEAM=<团队>`（工程里不写团队：取 `ios_team_id`，没配就用旧描述文件的 `TeamIdentifier`，记进 `resign.json` 的 `team_id`；derivedData `~/Developer/forks/wados-maa-build/auto-resign`）。新 `embedded.mobileprovision` 的 `ExpirationDate` 必须严格晚于旧值，否则挪回旧文件、判失败、不安装。最后 `xcrun devicectl device install app` 无线覆盖安装。日志在 `logs/ios-resign/<时间>.log`，留最近 20 份。
- **通知**（`id=ios-resign`，点开到 App 的签名页）：成功发 `passive`；手机离线、安装没成功这类暂时失败不发；第 6.5 天（或离到期不足 12 小时）还没续上、Xcode 账号要重新登录、有效期没后移、部署目录不对，发 `timeSensitive`，同一原因一天最多一次。
- **命令**：`status` 看状态、`bootstrap` 补记录、`run --trigger cli` 立刻续签、`shortcut-token` 给快捷指令重新生成 `resign_only` Token（只显示一次，旧的作废）。快捷指令的配法见 [docs/IOS_RESIGN_SHORTCUT.md](../../docs/IOS_RESIGN_SHORTCUT.md)。

