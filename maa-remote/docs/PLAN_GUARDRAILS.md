# 结构护栏规划（2026-11-27）

> **已实施（11-27）**：按 §6 的顺序做完，提交 1～6 是 `fc0fcf4`～`a9c2a25`，第 7 条是改这句的文档提交；未部署，也不需要部署。下文的基线数字已按装的时候实测改过（白名单装进去是 8 / 5 / 14 / 72 条），规则以 DEV_GUIDE §9「结构护栏」和代码为准。

## 0. 已定的（11-27）

- 做法是「棘轮」：现有违规登记进白名单，新增违规直接让单测失败，白名单只减不增。
- 四道护栏：依赖方向分 5 层；一个状态文件只有一个写入方；§8 每条不变量都对应一个真实存在的测试；复杂度只降不升。另加一个只读健康报告。
- 用标准库自己写（`ast` + `unittest`），不引入 import-linter。
- 修复批次做完马上装（修复批次 11-27 09:44 已部署，现在就能装）。

**线上零影响**：护栏代码只放在 `tests/` 和新目录 `tools/`，`deploy.py` 只拷 `SCRIPT_NAMES`，不会部署它们。装护栏这批**不用部署、不用重启守护进程**，`scripts/` 一行不改。

## 1. 总体做法

```
maa-remote/
  tools/structure.py          分析器：读源码（ast），算出四类「现状」；不 import scripts/ 模块
  tools/health_report.py      只读健康报告（§5）
  tests/structure_baseline.json  四类白名单 + 装的那天的初始数（给健康报告算进度）
  tests/test_structure.py     四道护栏 + 「白名单不比 main 多」+ 分析器自己的单测
```

每道护栏都是同一套比较：

| 情况 | 结果 |
|---|---|
| 现状里有、白名单里没有 | **红**：新增违规。报错写明是哪一行、违反哪条、该怎么改 |
| 白名单里有、现状里已经没了（或者变好了） | **红**：白名单过期。报错直接给出删掉或改小后的那一行，粘进去就行 |
| 两边一致 | 绿 |

第二条让白名单自动收紧：谁修好了一处违规，就必须顺手把白名单删掉那一条，不会留下「名义上允许」的空位。

**只减不增怎么保证**：`test_structure.py` 用 `git show main:maa-remote/tests/structure_baseline.json` 读 `main` 上的白名单，当前工作区的白名单比它多出任何一条（或者某条的数值变大）就红。部署第 1 步就在 `dev` 上跑单测，所以就算有人把扩大的白名单提交到 `dev`，也过不了部署。拿不到 `main`（不在 git 仓库里、CI 的浅克隆）就跳过这一条，其余照常检查。

漏洞：改 `tools/structure.py` 里的层表或豁免表也能绕开。约定是**层表和豁免表只能在用户放行后改**，写进 AGENTS.md；健康报告列出这两张表最近一次改动的提交，方便看到。

## 2. 四道护栏

### 2.1 依赖方向：5 层

范围：`scripts/*.py`、`daemon/*.py`、`deploy.py`。

| 层 | 是什么 | 模块 |
|---|---|---|
| L0 基础 | 时区、锁、原子写、路径、计划求值 | `maa_common` |
| L1 设施 | 设备、通知、证书、上游更新、外部数据、配置白名单；不含业务决策 | `maa_playcover`、`maa_notify`、`maa_tls`、`maa_upstream`、`maa_gamedata`、`maa_settings` |
| L2 领域 | 抄作业、作业链、素材权重、森空岛的计算和各自的状态 | `maa_copilot`、`maa_clearing`、`maa_farming`、`maa_skland` |
| L3 流程 | 自己就是一个进程入口、做完一件完整的事 | `maa_daily`、`maa_depot`、`maa_plan_card`、`maa_activity_watch`、`maa_copilot_worker`、`maa_ios_resign`、`maa_schedule` |
| L4 入口与服务 | argv 门面、HTTP API、常驻进程、运维脚本 | `maa_action`、`maa_api`、`maa_daemon`、`daemon/*.py`、`deploy.py` |

规则：

1. 只能 import **同层或下层**。函数里的延迟 import 也算（现在的环大多是靠延迟 import 藏起来的）；`if TYPE_CHECKING:` 里的也算方向。
2. 全图（含延迟 import，不含 `TYPE_CHECKING`）**不许有环**。
3. `scripts/` 里新加的模块不在层表里 → 红：「新模块先定层」。

现状（白名单初始内容）：

| 类型 | 条目 | 用到的东西 |
|---|---|---|
| 上行 | `maa_farming` → `maa_plan_card`（延迟） | `stage_drops`、`material_stage_candidates`、`current_activity`、`activity_deadlines`、`current_supply_choices` |
| 上行 | `maa_farming` → `maa_depot`（延迟） | `stock_by_name`、`consumption_rates_window`、`has_measured_consumption` |
| 上行 | `maa_activity_watch` → `maa_action` | `dispatch_blocker`、`publish_round`、`new_round_token`、`dispatch_batch` |
| 上行 | `maa_copilot_worker` → `maa_action` | 三条时间闸门（#13、#36）、`publish_round`、`dispatch_batch` |
| 上行 | `maa_schedule` → `maa_daemon` | `JOB_ORDER`、`next_run_for`、`today_slot_for`、`load_daemon_config` |
| 环 | `maa_action` → `maa_schedule` → `maa_daemon` → `maa_api` → `maa_action`，延迟 import 再拉进 `maa_copilot_worker` | 唯一的顶层环 |
| 环 | `maa_daily` ⇄ `maa_depot` | 日常记掉落；Depot 借 `require_executable`、`_drop_pairs` |
| 环 | `maa_plan_card` ⇄ `maa_farming` | 同上表第一行 |

环按「模块集合」登记：现状里出现的环必须是白名单里某个环的子集，否则红（新环，或者把新模块拉进了旧环）。

### 2.2 一个状态文件只有一个写入方

**「写入方」**是源码里直接对这个文件调落盘原语的模块。落盘原语：`atomic_write_json`、`atomic_write_text`、`Path.write_text` / `write_bytes`、`open(…, "w"/"a"/"x")`、`Path.open("w"/"a")`、`os.open`。调别的模块的函数去写（比如所有人都调 `maa_common.merge_last_run()`）不算写入方，这正是想要的形状：一个文件的读改写只在一处。

**怎么知道一处调用写的是哪个文件**（全静态，不跑代码）：

1. 参数是路径常量（`PLAN_PATH`、`maa_copilot.CARD_PATH`……）：分析器读 `scripts/` 里 `X_PATH = STATE_DIR / "…"` 这类赋值，自己拼出相对运行根目录的路径。
2. 参数是已知的路径函数（`_search_path(token)` → `state/maa/copilot/searches/<token>.json`，`_preview_path`、`_cache_path`、`stage_manager_state_path()`、`reload_flag_path()`）：分析器里一张小表。
3. 都认不出（局部变量 `path`、`target`、`self.path`）：必须在 `structure_baseline.json` 的 `write_sites` 里按「模块.函数」登记它写哪个文件。新写入点没登记 → 红：「登记这个写入点写的是哪个文件」。这张表是声明，不是违规，可以增加；但登记的结果照样受「一个文件一个写入方」约束。

**不算**：

- 锁文件（只为 `flock` 以 `a+` 打开的 `*.lock`）。
- 按场次的产物 `runs/<run_id>.{json,log,progress.json,png}`、`<run_id>-report.json`：一场只有一个进程写，**整个豁免**。（规划时想按种类记成两个文件，日常的归 `maa_daily`、抄作业的归 `maa_copilot_worker`；但截图由设备层 `maa_playcover.capture_geometry()` 替两种场次落盘，按种类记会多出一个假的写入方，装的时候改成整个豁免。）
- 运维脚本 `daemon/*.py`、`deploy.py`：它们在没有场次时由人工跑，单独列在豁免表里，健康报告照样列出它们写哪些文件。

现状（白名单初始内容，11-27 实测）：

| 文件 | 写入模块 | 怎么消（见 §4） |
|---|---|---|
| `agent-book/buttons.json` | `maa_action`、`maa_common`、`maa_copilot`、`maa_copilot_worker`、`maa_plan_card`（5） | Discord 残留，减法收尾整块删 |
| `copilot/searches/<token>.json` | `maa_action`、`maa_activity_watch`、`maa_copilot`、`maa_copilot_worker`（4） | D 删掉 watcher 那份；剩下的状态迁移收进 `maa_copilot` |
| `config.json` | `maa_common`（`update_config`）、`maa_plan_card`（`persist_activity_snapshot`）、`maa_upstream`（`persist_installed_versions`）（3） | 后两处改调 `update_config()` |
| `plan.json` | `maa_action`（`_save_override`）、`maa_plan_card`（`apply_auto_stage`）（2） | 收成 `maa_common` 里一个写场次覆盖的函数 |
| `activity_watch.json` | `maa_action`（`copilot_auto`）、`maa_activity_watch`（2） | D 删掉自动暂停开关后就只剩一个 |

HANDOFF 里记的「9 个」把按场次的四类产物也算进去了；按上面的口径是 5 个。

### 2.3 §8 每条不变量都要对应一个真实存在的测试

数据源就是 DEV_GUIDE §8 的表，不另外给测试打标记（少改 50 多个测试文件）：

1. 逐行解析 §8 表格：编号不许重复；标「切线后退役（编号不复用）」且没有「保留」字样的行豁免。
2. 「落点」一栏里反引号包着的名字，凡是长得像测试的（`test_*`、`*Tests`、`tests/test_*.py`），都必须在 `tests/` 里真实存在（类、函数或文件）。改名、删测试却没改文档 → 红。这一条现在 0 违规，不进白名单。
3. 每条未退役的不变量至少写明一个真实存在的测试。

现状：未退役 68 条（71 行减去 #7、#8、#14），54 条写明了真实存在的测试，**14 条没写**：#1、#3、#5、#5b、#5c、#6、#9、#10、#11、#12、#16、#17、#22、#23。HANDOFF 记的「67 条里 22 条」口径不同（可能只数了 `test_` 函数名）；按上面的口径是 14 条缺。

这 14 条里有些其实有测试、只是落点没写（比如 #1 有 `test_persisted_medicine_choice_cannot_disable_fixed_expiry_policy`）。消法：先补文档，真没有测试的再补测试。新加的不变量不写测试直接红。

### 2.4 复杂度只降不升

两个指标，按函数算（类里的方法按 `类.方法`），嵌套函数单独算、不计入外层：

- **圈复杂度**：1 + `if` / `for` / `while` / `except` / 三元 / `assert` / 推导式的 `for` 和 `if` / `match` 分支 / 布尔运算多出来的操作数（和 McCabe、ruff C901 同口径）。
- **行数**：`def` 到函数最后一行。

规则：

1. 不在白名单里的函数：圈复杂度 ≤ 15，行数 ≤ 100。
2. 在白名单里的函数：两个数都不许超过登记值；变小了就必须把登记值改成新值（报错给出新行）；降到阈值以内就删掉这一条。
3. 改名或搬模块（比如 M2 拆 `maa_action`）：在白名单的 `moved` 里写「旧名 → 新名」，新函数的数值不许超过旧条目；没写就按新函数算，过不了阈值。

范围：`scripts/`、`daemon/`、`deploy.py`，不管 `tests/`。

现状：1026 个函数，按 15 / 100 有 **72 个**进白名单（规划时数的是 75 个，嵌套函数单独算之后有 3 个降到阈值内）。最大的几个：

| 函数 | 圈复杂度 | 行数 |
|---|---|---|
| `maa_daily._execute` | 112 | 560 |
| `maa_copilot_worker._batch_run_locked` | 95 | 425 |
| `maa_api._APIRequestHandler._handle_post` | 75 | 221 |
| `maa_daily.extract_summary` | 80 | 164 |
| `maa_copilot_worker._run_activity_round` | 72 | 174 |
| `maa_farming.farming_result` | 52 | 196 |

（表里的数值含嵌套函数；装的时候按「嵌套单独算」重算，以白名单为准。）HANDOFF 记的「ruff 复杂度类告警 97 条」是 ruff 的口径；ruff 的 C901 / PLR09xx 现在一共 195 条（含测试和参数个数）。护栏只用自己这一套，ruff 的配置不动。

## 3. 和现有东西的关系

- `test_isolation.py` 要求每个测试文件第一个 import `_isolation`、`tearDownModule()` 里调 `assert_shared_home_clean()`，`test_structure.py` 照做。它只读仓库源码和 `git show`，不碰 HOME。
- `pyproject.toml` 的 ruff / pyright 范围加上 `tools/*.py`。CI 不用改：单测那一步自然带上护栏；CI 拿不到 `main` 时跳过「白名单不比 main 多」。
- 分析器不 import `scripts/` 模块（避免 import 时算路径、读配置），一律读源码。整套跑一遍预计 1 秒以内。

## 4. 白名单怎么消（不在这批里做，搭现有待办的车）

护栏只负责「不再变坏」；消违规不单独开批次，跟着本来就要动那块代码的待办一起做：

| 违规 | 搭哪趟车 | 动作 |
|---|---|---|
| 顶层环（`maa_schedule` → `maa_daemon`） | 可以单独做，很小 | `JOB_ORDER`、`next_run_for`、`today_slot_for`、`load_daemon_config` 搬到 `maa_schedule`，`maa_daemon` 反过来 import 它。改了守护进程，要部署 + 重启 |
| `buttons.json` 5 个写入方 | 减法收尾（删 Discord） | 整个文件和写它的代码一起删 |
| `activity_watch` → `maa_action`、`activity_watch.json` 2 个写入方、`searches` 里 watcher 那份 | D 抄作业降级 | 删掉自动抄作业后这些引用和写入一起消失 |
| `maa_copilot_worker` → `maa_action` | D 之后 | 三条时间闸门搬到下层（#13、#36 的落点跟着改），`publish_round` / `dispatch_batch` 留给入口层 |
| `maa_farming` → `maa_plan_card` / `maa_depot`、两个环 | C 自动定关打分 | 材料 → 关卡映射和活动关读法下沉到 `maa_farming`；消耗率读法留在 Depot 的只读部分或下沉到 L2 |
| `maa_daily` ⇄ `maa_depot` | 证据批 | `require_executable`、`_drop_pairs` 下沉 |
| `config.json`、`plan.json` 多写入方 | 证据批或 C | 改调同一个写函数，顺手消掉跨进程读改写的竞态 |
| §8 缺测试的 14 条 | 随手 | 先补落点里漏写的测试名，再补真缺的测试 |
| 复杂度 72 条 | 改到哪个函数就降哪个 | 不为降复杂度单独重构；`_execute` 在做 G5（续跑不重跑已完成的块）时拆 |

## 5. 只读健康报告

`python3 tools/health_report.py [--home ~/.wados-maa] [--days 30] [--json]`，在仓库里跑，不部署、不进 App。只读：不写任何文件、不联网、不发 Bark、不碰 `run.lock`。默认输出 Markdown，可以直接贴进 HANDOFF。

内容：

1. **护栏余量**：四类白名单各剩几条、装的那天是几条（基线文件里记着初始数）、最近一次缩小是哪个提交。层表和豁免表最近一次改动的提交。
2. **场次**（读运行根目录的 `runs/index.jsonl`，用 `maa_common.read_run_index()` 同一套宽读规则）：最近 N 天按种类（日常 / 抄作业）和场次（早 / 晚 / 手动）分的成功、失败、跳过、取消场数；成功率 = 成功 /（成功 + 失败 + 取消），跳过单列；失败按 `failure` 分布；`retries`、`restarts`、`game_exits`、`rescue` 不为 0 的场数；代理失误的关（`fights` 里 `wiped`）。**注明局限**：错过、锁冲突、计划卡失败现在不进索引（证据批第一条），这部分成功率偏高。
3. **fix 占比**（`git log --since`）：最近 N 天各 `type` 的提交数，fix /（feat + fix + refactor），按改动目录分 `maa-remote` / `gui` / `ios` / `shared`；没有 `type:` 前缀的旧提交单列。

## 6. 提交顺序（放行后）

一条一个提交，全部只动 `tests/`、`tools/`、`pyproject.toml` 和文档：

1. `test: 依赖方向分 5 层，新的上行 import 和导入环让单测失败`（`tools/structure.py` 骨架 + 层表 + 基线文件 + 测试 + 分析器自测）
2. `test: 状态文件只许一个模块写，新增写入方让单测失败`
3. `test: §8 每条不变量都要写明一个真实存在的测试`
4. `test: 函数复杂度和行数只降不升`
5. `test: 结构护栏的白名单不许比 main 多`
6. `chore: 加只读健康报告`
7. `docs: DEV_GUIDE 和 AGENTS 写明结构护栏`：DEV_GUIDE §9 新增「结构护栏」一节（规则、报错怎么读、白名单怎么缩、层表放行规则）；§8 开头「每一条都有单测」改成「由 `test_structure.py` 守着」；AGENTS.md 加两行（新模块先定层；白名单只减不增，层表和豁免表要放行）；HANDOFF 更新。

**验证**：

- 整套单测、ruff、pyright 照常 0 问题。
- 分析器自测：在临时目录里造小源码树，四类违规各造一个，确认红而且报错写清了怎么改；再造「白名单过期」和「白名单比 main 多」各一个。
- 在真代码上手动试一次：临时在 `maa_common` 里加一行 `import maa_action`、在 `maa_daily` 里加一处直接写 `plan.json`，确认红；还原后确认绿。
- 用 `--home ~/.wados-maa` 跑一次健康报告，结果贴进 HANDOFF。

## 7. 待你拍板

1. **分层归属**：按 §2.1 的表，`maa_depot` 放 L3（它自己是 04:30 的进程入口），`maa_api` 和 `maa_action` 同在 L4。**推荐**照表。另一种是把 `maa_api` 单独放到 `maa_action` 下面一层，那样 `maa_api` → `maa_action` 也算上行，多一条违规，但更符合「API 写操作走子进程」的现状。
2. **复杂度阈值**：**推荐** 15 / 100 行（75 条进白名单，抓得住真正的膨胀）；更严的 10 / 80 行会有 152 条，白名单太长，没人看。
3. **白名单不比 main 多**：用 `git show main:` 对比，部署前跑单测就能拦住。**推荐**做。
4. **运维脚本**（`daemon/*.py`、`deploy.py`）：**推荐**进依赖分层（L4），不进单写入规则（人工在没场次时跑）。
5. **顶层环要不要这批顺手消**：**推荐**这批只装护栏、不碰 `scripts/`（零部署）；顶层环装完后单独一个提交消，那个提交要部署 + 重启守护进程，时间另约。
