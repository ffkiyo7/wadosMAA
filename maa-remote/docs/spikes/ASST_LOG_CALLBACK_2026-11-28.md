# asst.log 回调 JSON 离线对照（2026-11-28，北京时间）

> 范围：`docs/EVAL_RUST_2026-11-26.md` §5.4 的 A 步「离线对照」。把 MaaCore `asst.log` 里真实场次的回调 JSON 和同一场的 maa-cli 文本日志逐条对齐，判断给 maa-cli 打补丁输出 JSONL（L1）值不值。
> 依据：`dev` @ `c67caf2` 的解析代码（`maa_daily.py`、`maa_copilot_worker.py`、`maa_clearing.py`、`maa_depot.py`）直接跑在线上日志上的结果；`~/.wados-maa/state/maa/runs/` 的索引、日志、战报；maa-cli `v0.7.8` 的 `--help` 和二进制字符串。全程只读：没跑 `maa run` / `maa copilot`，没写 `~/.wados-maa`。

## 结论

**L1 现在不值得做。** 回调 JSON 的覆盖面够：25 个解析点里 18 个能直接从 JSON 拿到，而且信息更多（物品 ID、掉落类型、星级、taskid）。但拿到这些 JSON 不用打补丁，因为 **MaaCore 的 `asst.log` 已经把每条回调原样记下来了**：11-14 以来经历 6 个 MaaCore 版本，格式没变，36141 条回调解析失败 0 条。用 `maa` 子进程的 PID（日志行里的 `[Px…]`）加上场次时间窗，就能切出本场的全部回调。

| 项 | 结论 |
|---|---|
| 三分类 | JSON 里有 **18**，只有 maa-cli 自己算或自己打印 **4**，都没有 **3**（§3） |
| 文本解析丢信息、误判 | 4 类实例（§4）：代理失误批次数少算（3 场）、掉落只有名字没有 ID 导致记账判红（1 场）、剿灭和刷理智在流式输出里分不清（1 场，#69 已修）、掉落识别失败没被发现（1 场，两边都没有掉落数据） |
| 推荐做法 | **L0：直接读 `asst.log` 的回调行**，先影子对照，再逐个替换高价值解析点，文本解析留作兜底（§5.2）。约 2.5～3 天，不碰 maa-cli 和 brew |
| L1 | 和 L0 拿到的 JSON 内容完全一样，多出来的只是一份稳定契约。代价仍是 3～5 天，加上自编译 maa-cli、改 07:50 的更新流程。先不做；上游以后要是有了这个开关，换数据源只要约 0.5 天（§5.4） |
| 上游 | 可以给 maa-cli 提一个 issue，申请可选的回调 JSONL 输出，要点见 §5.4。**没有提交** |

## 1. 数据来源

| 项 | 实测 |
|---|---|
| 位置 | `maa dir log` → `~/Library/Application Support/com.loong.maa/debug/`，和 `tools/evidence_pack.py` 的 `default_debug_dir()` 是同一个目录 |
| 文件 | `asst.log`（63.9 MB，11-21 19:32 起）和 `asst.bak.log`（64 MB，11-14 08:03～11-21 19:32）。满 64 MB 轮转，只留一份旧文件，约 7 天一轮 |
| 回调行格式 | `[2026-11-28 08:03:34.482][INF][Px45810][Tx41459] Assistant::append_callback \| SubTaskExtraInfo {…}`，一条回调一行，JSON 原样保留 |
| 稳定性 | 两份文件里有 v6.22.0～v6.23.2 共 6 个 MaaCore 版本，格式一致；36141 条全能 `json.loads`，没有截断 |
| 本场归属 | `Px` 就是 `maa` 进程的 PID（`run_maa()` 直接 `Popen` maa，中间没有包装进程）。开发副本和线上共用这个 `asst.log`，11-24 00:02～00:16 开发副本的抄作业也写在这里面，所以必须按 PID 过滤 |
| 回调分布 | SubTaskStart 17964、SubTaskCompleted 14654、SubTaskExtraInfo 2195、ConnectionInfo 336、SubTaskError 293、TaskChainStart 261、TaskChainCompleted 235、ReportRequest 82、AsyncCallInfo 55、AllTasksCompleted 42、TaskChainError 13、TaskChainStopped 11 |
| ExtraInfo 种类 | EnterFacility、InfrastConfirmButton、ProductOfFacility、FightTimes、SanityBeforeStage、RecruitTagsDetected、RecruitResult、ExceededLimit、StageDrops、RecruitTagsRefreshed、CreditFullOnlyBuyDiscount、CopilotAction、RecruitTagsSelected、UseMedicine、BattleFormation(Selected)、RecruitNoPermit、DepotInfo、CopilotListLoadTaskFileSuccess、NotEnoughStaff、RecruitSpecialTag |
| 隐私 | 回调里没有 Token、手机号或账号 ID。会出现本机路径（抄作业 `file_name` 带家目录用户名）和企鹅物流的幂等键，留作证据时要按 `evidence_pack` 的规则脱敏 |
| maa-cli 现有开关 | `-v`～`-vvv`、`-q`、`--log-file`（只是把文本日志改写到文件）、`--no-summary`，没有回调 JSON 输出。`-vvv` 只把 maa-cli **不认识**的回调原样打出来（`UnknownSubTaskExtraInfo: {…}`、`UnknownSubTaskStart: {…}`），外加 `Adding task [名字] with params`；认识的照样翻成文本（`StageDrops` 仍是 `Drops: …`），所以 `-vvv` 替代不了 L1 |

## 2. 对照的场次

`asst.log` 覆盖期里，索引中没被跳过的场次全部对过：共 33 行，其中日常 32 行、抄作业 1 行（成功 21、失败 8、取消 4）。下表列出有代表性的几场。脚本做的事见附录。

| 场次 | 索引 | 文本解析（dev 代码） | 回调 JSON | 差异 |
|---|---|---|---|---|
| `2026-11-28-pm-220009` | 成功 | OS-9 7 次，掉落 4 种 | 一批，`cur_times` 7，`stars` 3，掉落带 itemId | 一致 |
| `2026-11-21-am-080046` | 成功 | TL-7 53 次，临期药 10 | 8 批 `cur_times` 合计 53，UseMedicine 合计 10（都是临期） | 一致 |
| `2026-11-28-am-080001` | `inventory` | 掉落里有 `Unknown ×1`、`furni ×1` | `UNKNOWN_DROP` 两条（itemId 为空）、`FURNITURE`（`furni`），其余都是 `NORMAL_DROP` / `EXP_LMB_DROP` 并带 ID | JSON 能按类型排除；文本只有名字（§4-2） |
| `2026-11-27-am-080001` | 成功 | 「16 次」，掉落只有 7 次那一批 | 第一批：`SubTaskError` 原因 `drop recognition error`；FightTimes 显示完成 16 次，StageDrops 只有 `cur_times` 7 | 两边都没有那 9 次的掉落（§4-4） |
| `2026-11-23-am-080001` | `proxy` + 救场 | 打空；**代理失误 1 批**，返还 126 | 2 批，每批 `SANITY_DROP`（`AP_GAMEPLAY`）、`stars` 0、`FightMissionFailed` | 批次数少算（§4-1） |
| `2026-11-24-am-095250` | `proxy` + 救场 | 打空；1 批，返还 168 | 2 批 | 同上 |
| `2026-11-24-pm-220008` | `proxy` + 救场 | 打空；1 批，返还 378；StartUp 撞上 `GameOffline` | 2 批；StartUp（taskid 1）里有 `SubTaskStart` `OfflineConfirm` | 批次数少算；掉线一致 |
| `2026-11-25-pm-220009` | `proxy` + 救场 | 打空；1 批，返还 126 | 1 批 | 一致 |
| `2026-11-24-am-080055` | `task_failed`（旧代码） | dev 判打空（OS-7 1 批 84），会记 `proxy` | 剿灭 taskid 2 Completed（掉落里混了 `SANITY_DROP` 理智 ×1）；刷理智 taskid 3 Stopped、`FightMissionFailed` | dev 和 JSON 一致；旧代码误判（§4-3） |
| `2026-11-20-pm-220042` | `task_failed` + 后备关 | 两趟所有块都是 Error | 每条链都是 `TaskChainError`；StartUp 的 `SubTaskError` 带 `pre_task: StartUp@GameStart` | 一致；JSON 多给出卡在哪一步 |
| `2026-11-25-now-002300` | 取消 | StartUp Unfinished | StartUp Stopped，`ConnectionInfo` 连续 `ScreencapFailed` | 一致 |
| `2026-11-19-now-223914` | `task_failed` | 日志被 22:39:54 那场同名文件覆盖了 | 这 25 秒里 `asst.log` 一行都没有，MaaCore 根本没启动 | 都没有（§4-5） |

表外其余 18 场成功的日常，次数和掉落两边逐种一致。

## 3. 解析点三分类

「JSON 里有」指本场的回调 JSON 能直接给出这项信息，必要时按 taskid 对一下 `daily.toml` 的任务顺序（`render_daily_toml()` 不写 `condition`，顺序是确定的）。

| # | 解析点（代码） | 文本来源 | 回调 JSON | 归类 |
|---|---|---|---|---|
| 1 | 流式任务链起止 `_TASK_EVENT_RE`、`_stream_segments()`、`_stream_blocks()`、`current_fight_lines()` | `Fight Start` / `… Completed` | `TaskChainStart/Completed/Error/Stopped`，**带 taskid**，剿灭和两块刷理智能分开 | JSON 里有 |
| 2 | 汇总结果行 `_SUMMARY_RESULT_RE`、`task_blocks()`、`_task_state()`、`_summary_completed()`、`_named_task_sections()`、`farming_block_sections()` | `[刷理智] 08:00:43 - 08:17:58 (17m 14s) Completed` | 状态来自 TaskChain*；有 Start 没有收尾就是 Unfinished；块名按 taskid 对 `daily.toml` | JSON 里有（块名自己对） |
| 3 | 每批发起 `Mission started (N times …)` | maa-cli 合并 FightTimes 和 StartButton2 后打印（推断：理智不够、没开打的 FightTimes 不会打印） | `FightTimes`（`series`、`sanity_cost`、`times_finished`） | JSON 里有 |
| 4 | 每批掉落 `_drop_batches()`、`_parse_drop_items()`、`_drop_pairs()` | `Drops: 化合切削液 × 7, …` | `StageDrops`：`itemId`、`itemName`、`quantity`、`dropType`、`stars`、`cur_times`、`stage.stageId` | JSON 里有，信息更多 |
| 5 | 代理失误 `_sanity_refund()`、`proxy_failures()`、`fight_wiped_out()`、`_REFUND_LINE_RE` | 掉落项里出现「理智」 | `dropType: SANITY_DROP` / `itemId: AP_GAMEPLAY`、`stars: 0`、`SubTaskStart` `FightMissionFailed` / `PrtsErrorConfirm`，每批一条 | JSON 里有，判据更稳 |
| 6 | 临期药 `_expiring_medicine_used()` 的流式分支 | `Use N expiring medicine` | `UseMedicine`（`count`、`is_expiring`，以及每种药的 `expire_days` / `inventory` / `use`） | JSON 里有 |
| 7 | 理智 `Current sanity` | `Current sanity: 18/208` | `SanityBeforeStage`（`current_sanity`、`max_sanity`） | JSON 里有 |
| 8 | 掉线 `offline_tasks()`、`never_logged_in()` | `GameOffline` | `SubTaskStart` 任务 `OfflineConfirm`，带 taskchain 和 taskid，不用再把流式段和汇总名配对 | JSON 里有 |
| 9 | 连接失败 `connect_failed()`、`run_maa()` 里的 ScreencapFailed 计数 | `ConnectFailed` / `ScreencapFailed` / `TouchModeNotAvailable` | `ConnectionInfo.what`；连接结果看 `AsyncCallInfo` 的 `Connect.ret` | JSON 里有 |
| 10 | `AllTasksCompleted` | 同名行 | `AllTasksCompleted.finished_tasks` | JSON 里有 |
| 11 | 基建 `EnterFacility`（战报的设施计数、`_made_progress()`） | `EnterFacility Mfg #0` | `EnterFacility` / `ProductOfFacility`（`facility`、`index`、`product`） | JSON 里有 |
| 12 | 公招 `Recruited` / `Refreshed` / `RecruitTagsRefreshed` | 汇总的 `Refreshed 2 times` 等 | `RecruitTagsRefreshed.count`；招募次数等于 `SubTaskStart RecruitConfirm` 的条数（`2026-11-24-am-095250` 对上 4 次） | JSON 里有 |
| 13 | 剿灭 `annihilation_consumed()`、剿灭次数 | `[每日剿灭]` 段、`Fight … times` | 剿灭那个 taskid 的 StageDrops（`stageCode` 米诺斯；`REWARD_DROP` 合成玉的数量也在里面） | JSON 里有 |
| 14 | 抄作业进度 `_copilot_summary()` | `MissionStart`、`CurrentSteps Deploy 逻各斯` | `SubTaskStart` BattleStart*、`CopilotAction`（`action`、`target`） | JSON 里有 |
| 15 | 抄作业胜负 `copilot_outcome()` | `Copilot Completed/Error/Stopped` | TaskChain*；另外 `SubTaskStart` `StageDrops-Stars-3` 等带出星级，文本里没有 | JSON 里有 |
| 16 | 多作业进度 `list_started_files()` | `-vvv` 下的 `UnknownSubTaskExtraInfo: {` | `MultiCopilotTaskPlugin`（`file_name`、`stage_name`） | JSON 里有 |
| 17 | 导航 / 收尾 `[标签] … Completed`（`_navigate_to_stage()`、`settle`） | 汇总行 | TaskChainCompleted 加 taskid 顺序 | JSON 里有 |
| 18 | 仓库、练度 `_json_objects_after()` | `Depot: {…}` / `OperBox: {…}`（maa-cli 已原样打出 JSON） | `DepotInfo` / `OperBoxInfo` | JSON 里有（现在就是读 JSON） |
| 19 | 汇总次数 `_fight_times()` 的汇总分支、`used N medicine (M expiring)` | `Fight OS-7 6 times` | 这个数字是 maa-cli 累加的「发起次数」，代理失误的批次也算进去（`2026-11-23-am-080001` 写 6 次，实际 0）。JSON 只有零件（`cur_times`） | 只有 maa-cli 算 |
| 20 | 汇总的块名、`Unstarted`、起止 `HH:MM:SS`、`Summary` 和分隔线 | maa-cli 按 TOML 记录 | JSON 没有「已追加、还没开始」的通知；时间要用 `asst.log` 的行时间代替 | 只有 maa-cli 算 |
| 21 | maa-cli 自己的状态行 `NO_FRAME_LINE_RES`、`never_saw_the_game()` | `Updating hot update files...`、`Detected connection with PlayTools`、`Game is already running!` | 不在 JSON 里。但要回答的问题（一帧画面都没拿到）JSON 能答：没有任何 SubTaskStart，`ConnectionInfo` 一直是 ScreencapFailed | 只有 maa-cli 打 |
| 22 | 退出原因和返回码 | `Error: Some error occurred during running task!`、`Error: Interrupted by user!` | 不在 JSON 里 | 只有 maa-cli 打 |
| 23 | 我们自己写的说明行 `GAME_EXITED_NOTE`、`OFFLINE_GAVE_UP`、`CONNECT_GAVE_UP`、`SCREENCAP_SETTLE_NOTE`、`maa run 超时`、熔断说明 | 我们写进日志的中文行 | — | 都没有（这些值在进程里本来就是结构化的） |
| 24 | 主页截图 OCR `verify_home_screenshot()` | ocrbox | — | 都没有 |
| 25 | MaaCore 识别本身出错（掉落没认出、数量认错） | `FailedToRecognizeDrops`、`雪地用多功能探测器 × 1` | 一样错；JSON 只多给出 `SubTaskError` 的原因 | 都没有 |

## 4. 现有文本解析丢信息、误判的实例

| # | 现象 | 场次和行 | 原因 | JSON 能不能补 | dev 上的现状 |
|---|---|---|---|---|---|
| 1 | 代理失误批次数少算：战报「刷理智」那一项写「代理指挥失误 1 批」，实际是 2 批 | `2026-11-23-am-080001`（`runs/2026-11-23-am.log` 第 13～20 行有两批 `Drops: 理智 × 63`，汇总第 28～31 行），以及 `2026-11-24-am-095250`、`2026-11-24-pm-220008`。旧代码的战报备注按流式输出数，写的是 2 批，同一份战报前后对不上 | `fight_outcomes()` 按汇总段切块，汇总段里每一批是编号行 `1. 理智 × 63`，`_drop_batches()` 只认 `Drops:`，一批都切不出来，`proxy_failures()` 就退回「批次数不可知，按 1 计」 | 能：每批一条 `SANITY_DROP` 和一条 `FightMissionFailed` | **仍会少算**（今天用 dev 代码跑这三场，结果都是 1 批）。只影响战报上的数字；打空判定和返还总数是对的 |
| 2 | 掉落只有名字：`Unknown`、`furni` 记账失败，整场判红 | `2026-11-28-am-080001`（`runs/2026-11-28-am-080001.log` 第 42、51 行），战报备注「item_index.json 找不到战报掉落：Unknown」 | 文本只有物品名，记账要按名字反查 item_index | 能：`dropType` 是 `UNKNOWN_DROP` / `FURNITURE`，可以直接排除；正常掉落带 `itemId`，不用反查。文本还把两条 `Unknown` 合成了 ×1 | #73 已改成「查不到的跳过、不判红」，**未部署**。线上还是 `cb3bed8`，再遇到同样情况还会判红 |
| 3 | 剿灭和刷理智在流式输出里都叫 `Fight`，剿灭的真掉落盖住了刷理智打空 | `2026-11-24-am-080055`，索引记成 `task_failed`；`2026-11-18-am-080008` 剿灭那一批的掉落里也混着「理智 ×1」 | 流式行不带 taskid | 能：taskid 2 是剿灭，taskid 3 是刷理智 | #69 改成按汇总段切块，dev 判 `proxy`，和 JSON 一致 |
| 4 | 掉落识别失败没被发现：汇总写「16 次」，掉落只有 7 次的 | `2026-11-27-am-080001`（第 13 行 `FailedToRecognizeDrops`，第 85 行 `Fight OS-9 16 times`） | 第一批 9 次的掉落 MaaCore 没认出来，库存估算少记了 9 次，战报也看不出来 | 补不了数据（JSON 里也没有），但信号两边都有：文本的 `FailedToRecognizeDrops`、JSON 的 `SubTaskError` | 没处理。改起来不依赖 L1：战报和索引补一句「N 次掉落没认出」即可 |
| 5 | 数量认错：活动代币一批只认出 ×1 | `2026-11-27-pm-220007` 第 14 行；`2026-11-28-am-080001` 第 51、57 行 | MaaCore 的 OCR | 补不了（JSON 一样是 1） | 不影响判定；04:30 仓库对表会纠正 |
| 6 | 失败场的证据都没了 | `2026-11-19-now-223914`（25 秒，`task_failed`） | 当时日志名不带时分秒，被 22:39:54 那场同名文件覆盖；这期间 `asst.log` 一行都没有，失败发生在进 MaaCore 之前 | 补不了 | 11-24 起日志名已带时分秒 |

盘点表里两条待办和 JSON 的关系：

- 主关空跑补跑不看登录是否成功（`2026-11-20-pm-220042`）：文本里也有 `[启动国服] Error`，这是判断逻辑没用上，不缺数据。
- 进度文件的 `fight.done` / `drops` 按整份输出算：按 taskid 取刷理智那条链就能修；文本按汇总段切也能修。

## 5. 结论与做法

### 5.1 L1 值不值

回调 JSON 值得用，L1 不值得做。

- 值得用：#1～#18 这 18 个解析点 JSON 都能直接给出，§4 的 1～3 号问题换成 JSON 后自然消失，掉落还能拿到物品 ID。
- 不值得做：L1 输出的每条回调内容就是 `asst.log` 里那一行的 JSON，覆盖面多不出一项。L1 额外带来的只有三点：一份稳定契约、每场一个文件、一条「任务已追加」记录。为此要装 Rust、自编译 maa-cli、改 07:50 的上游更新流程，补丁能不能被上游接受也不确定。

### 5.2 更省的办法：直接读 `asst.log` 的回调行（L0）

| 步 | 内容 | 代价 |
|---|---|---|
| 1 | 新建只读模块：读 `asst.log` 和 `asst.bak.log`（场次中途轮转时两份都要读），按 `maa` 子进程 PID 加时间窗过滤 `append_callback` 行，解析成事件列表。`run_maa()` 已经有 `process.pid`，开跑时把它记下来。新模块要先在 `tools/structure.py` 的 `LAYERS` 里定层，**需要你放行** | 0.5 天，测试用真实 `asst.log` 片段做夹具 |
| 2 | 影子对照：每场结束后用 JSON 再算一遍块状态、刷理智每块的批次、打空、掉落（按 itemId）、掉线所在的块、没认出的批次，写进索引行；和文本结果不一致时 `evidence` 记下差异。判定仍用文本 | 0.5 天，然后跑约 10 场（不占人） |
| 3 | 替换：`farming_block_sections()`、`proxy_failures()`、`_drop_pairs()`、`offline_tasks()`、`task_blocks()` 改成 JSON 优先、文本兜底；库存记账改用 itemId | 1～1.5 天 |
| 4 | 自检：回调行格式对不上，或者某场开过 maa 却切不出一条回调时，退回文本解析，并在索引里记 `callbacks: "missing"`；健康报告单列这个计数 | 含在上面 |

风险和对策：

| 风险 | 对策 |
|---|---|
| `asst.log` 是 MaaCore 的内部日志，格式可能变 | 严格解析，格式不对就退回文本，并且留下计数。两周内 6 个版本格式没变过 |
| 64 MB 轮转 | 两份文件都读；约 7 天一轮，一场里不会转两次 |
| 开发副本和线上共用这个日志 | 按 PID 过滤 |
| 熔断要实时数批次（每 5 秒采样一次） | 第一期只做事后判定，熔断继续用流式文本。之后可以增量读 `asst.log` 的尾部 |

### 5.3 替不掉的怎么办

| 类 | 做法 |
|---|---|
| #19 汇总次数 | 改成自己算：刷理智那条链里，非 `SANITY_DROP` 批次的 `cur_times` 加起来。比 maa-cli 的数字更准，maa-cli 会把打空的批次也算进去 |
| #20 块名、Unstarted、起止时间 | 块名和 Unstarted 用 `daily.toml` 的任务顺序对 taskid（我们自己渲染的 TOML，没有 condition）；时间用 `asst.log` 的行时间 |
| #21 maa-cli 状态行 | 「一帧画面都没拿到」改用 JSON 判断：本 PID 下没有任何 SubTaskStart，`ConnectionInfo` 全是 ScreencapFailed。白名单正则以后可以删 |
| #22 退出原因、返回码 | 继续用进程返回码，加上文本里那一行 `Error:` |
| #23～#25 | 不受影响。#23 本来就该在进程里直接传结构化值，不该从日志里解析回来；#25 按 §4-4 补一个提示 |

### 5.4 上游提案要点（未提交）

可以给 `MaaAssistantArknights/maa-cli` 开一个 issue。上游 `main` 有没有类似功能**没查**，本机 `v0.7.8` 确认没有。

- 新增可选开关 `--callback-log[=PATH]`（或环境变量 `MAA_CALLBACK_LOG`），默认关闭，不影响现有文本输出。
- 每条回调写一行 JSON：`{"time": "<带毫秒的 RFC 3339>", "msg": "SubTaskExtraInfo", "code": <AsstMsg 数值>, "payload": <MaaCore 原样 JSON>}`，每行写完就 flush。
- 每追加一个任务写一行 `{"msg": "TaskAppended", "taskid": 2, "type": "Fight", "name": "刷理智", "params": {…}}`。taskid 和 TOML 里任务名的对应关系只有 maa-cli 知道。
- 结束时写一行 `{"msg": "Exit", "reason": "Completed|Error|Interrupted", "code": <退出码>}`。
- 理由：下游自动化需要无损数据，文本是给人看的；`Depot` / `OperBox` 已经在原样输出 JSON，说明有先例。估计约 50～80 行 Rust，集中在 `run/callback` 和追加任务的地方。
- 如果上游接受，我们只需把 L0 读取模块的数据源从 `asst.log` 换成这个文件。payload 相同，解析代码不用动，约 0.5 天。

### 5.5 代价估算

| 做法 | 我们的工作量 | 额外负担 | 覆盖面 |
|---|---|---|---|
| L0 读 `asst.log` | 2.5～3 天，另加约 10 场影子 | 依赖 MaaCore 内部日志格式（有兜底） | 18 / 25 |
| L1 自己打补丁 | 3～5 天（同 EVAL §5.3） | 装 Rust 1.88+、自编译、不再走 brew、改 07:50 更新流程，长期跟进上游版本 | 18 / 25，和 L0 一样 |
| 上游 issue | 写 issue 约 1 小时；要提 PR 还得先做 Spike B（装 Rust、编译），再加 0.5～1 天 | 被不被接受不由我们决定 | 被接受后换数据源约 0.5 天 |

## 附：复现

对照脚本没有放进仓库，做法是：`grep -a append_callback` 两份 `asst.log`，按行首时间和 `Px` 切出每个索引场次的事件；对同一场的 `runs/*.log`（含 `-salvage`、`-fallback`），在 `WADOS_MAA_HOME` 指向空目录的情况下直接调 `maa_daily.task_blocks()` / `fight_outcomes()` / `_drop_pairs()` / `proxy_failures()` / `offline_tasks()`；然后逐场比较块状态、次数、按名字的掉落、代理失误批次和掉线的块。

**注意**：`asst.log` 已经 63.9 MB，下一场（11-29 08:00）就会轮转，`asst.bak.log` 里 11-14～11-21 的回调会被覆盖。本文引用的 `2026-11-18-am-080008`、`2026-11-19-now-223914`、`2026-11-20-pm-220042` 的 JSON 证据之后就查不到了；要保留的话，先用 `tools/evidence_pack.py` 打包。
