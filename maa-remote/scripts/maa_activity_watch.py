#!/usr/bin/env python3
"""活动上线后自动把「上游有导航定义的关」抄一遍（四期步骤 2b / 2c）。

每 15 分钟一 tick，做四件事：

1. 读 `maa activity Official`，判断活动是否轮换 / 结束（沿用三期的空窗闸门）；
2. 排目标集合：当期前缀在本地关卡索引里的全部关 ∩ 上游导航键 − 已通关 − 退避中；
3. 按理智预算排出这一轮的 `(关, 模式)` 条目，写 `searches/<token>.json` 并发一张
   「已排程」卡（只有一个「取消本轮」按钮）；
4. 到点、不在 blackout、`run.lock` 空闲、游戏没在跑时派 `run-batch`。

**静默执行、事后汇报**（D11）：不等用户确认，跑完发一条多关战报。

2026-12-02 起另有三件事，和自动作业是否暂停无关（`_upstream_tick()` / `_deadline_reminders()`）：

- 当期活动按游戏数据认（活动一开就有），上线推送写明关卡截止和商店截止；
- MAA 上游每适配一批活动关推一次；还有关没适配时，每小时看一次上游资源有没有新提交，
  有才拉（只拉 MaaCore + 资源，不动 maa-cli）；
- 截止提醒：关卡剩 3 天、最后一晚，商店开始倒数、最后一晚，各一次（北京时间 20:00）。
  活动结束后不再推「已结束」，只有真收掉了一轮没打完的条目才说一声。
"""

from __future__ import annotations

import fcntl
import os
import sys
from datetime import datetime, time, timedelta
from pathlib import Path
from typing import Any

import maa_action
import maa_clearing
import maa_copilot
import maa_farming
import maa_gamedata
import maa_notify
import maa_plan_card
import maa_playcover
import maa_upstream
from maa_common import (
    BEIJING,
    LAST_RUN_PATH,
    LAST_RUN_SCHEMA_VERSION,
    STATE_DIR,
    Config,
    atomic_write_json,
    check_schema,
    discord_request,
    discord_token,
    load_config,
    load_json,
    now_beijing,
    retire_discord_components,
    state_lock,
    WATCH_PATH,
)


WATCH_LOCK_PATH = STATE_DIR / "activity_watch.lock"
# Consecutive empty snapshots required before a prepared round is retired.
EMPTY_OBSERVATIONS_BEFORE_IDLE = 2
# 一轮里最多现搜多少关：搜一关要 5~20s，无上限会让一次 cron 拖到十几分钟。
# 排不下的关下一 tick 继续，不会丢。
MAX_SEARCHES_PER_TICK = 6


def _search_path(token: str) -> Path:
    return maa_copilot.SEARCHES_DIR / f"{token}.json"


def _notify(
    config: Config, title: str, description: str, color: int, *, level: str = ""
) -> None:
    level = level or (
        "timeSensitive"
        if color == 0xED4245
        else "passive"
        if color == 0x99AAB5
        else "active"
    )
    maa_notify.notify(
        title[:256],
        description[:600],
        level=level,
        url="wadosmaa://copilot",
    )
    channel_id = str(config.get("channel_id") or "").strip()
    if not channel_id.isdigit():
        return
    try:
        token = discord_token()
        discord_request(
            token,
            "POST",
            f"/channels/{channel_id}/messages",
            {
                "embeds": [
                    {
                        "title": title[:256],
                        "description": description[:1500],
                        "color": color,
                        "timestamp": now_beijing().isoformat(),
                    }
                ],
                "allowed_mentions": {"parse": []},
            },
        )
    except Exception as exc:  # noqa: BLE001 — (c) 通知发送失败不阻断监控（#63）
        print(f"活动监控 Discord 通知失败：{type(exc).__name__}: {exc}", file=sys.stderr)


def _supersede_round(token: str, config: Config) -> bool:
    """作废一轮还没开打的条目；如有 Discord 卡片消息则顺手收掉它的按钮。"""
    if not token:
        return False
    changed, message_id = maa_copilot.supersede_search(token)
    if not changed:
        return False
    if message_id and str(config.get("channel_id") or "").strip().isdigit():
        try:
            retire_discord_components(config, message_id)
        except Exception as exc:  # noqa: BLE001 — (c) 旧轮按钮已失效，收不掉只打日志
            print(
                f"旧活动卡按钮收起失败但已经失效：{type(exc).__name__}: {exc}",
                file=sys.stderr,
            )
    return True


def _save(state: dict[str, Any], at: datetime) -> dict[str, Any]:
    state["updated_at"] = at.isoformat()
    atomic_write_json(WATCH_PATH, state)
    return state


# ---------------------------------------------------------------------------
# 2b 目标集合
# ---------------------------------------------------------------------------

def collect_targets(
    config: Config,
    state: dict[str, Any],
    prefix: str,
    index: dict[str, Any],
    ledger: maa_copilot.Ledger,
    roster: dict[str, Any] | None,
    at: datetime,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """`(要打的关, 排除掉的关及原因)`，顺序已按「数字 → EX → S」排好。

    排除的四种理由各自的语义不同，卡片要分开显示：

    - `no_nav`：导航不过去——当期活动是「这期在上游没有一个锚点键 / 游戏数据里还没有
      这关」，其余的关是上游没写导航定义（D8 / 不变量 #37）；
    - `not_indexed`：有导航键但本地 Tile-Pos 索引里没有，进去也会被拒；
    - `zone_unopened`：森空岛该活动的 zone `totalStage == 0`（D9）——等热更新，不记失败；
    - `cleared`：记账齐全或 zone 全清（D10）；
    - `daily_cap`：今天已经打满 `auto_copilot_max_attempts_per_day` 次还没通，明天再说；
    - `backoff`：本轮搜过、练度不满足 / 暂无作业，还没到重试点。
    """
    nav_of = maa_copilot.copilot_nav_checker(config, prefix, index)
    layout = maa_gamedata.load_layout()
    retry_minutes = max(5, int(config.get("activity_search_retry_minutes", 30)))
    targets: list[dict[str, Any]] = []
    excluded: list[dict[str, Any]] = []
    for code in maa_copilot.activity_stage_codes(index, prefix):
        supported, detail = nav_of(code)
        if not supported:
            excluded.append({"stage": code, "reason": "no_nav", "detail": detail})
            continue
        resolved = maa_copilot.resolve_copilot_stage(code, index)
        if resolved is None:
            excluded.append({"stage": code, "reason": "not_indexed", "detail": ""})
            continue
        stage_id = resolved[0]
        skland_done = maa_gamedata.skland_cleared(
            layout, roster, maa_gamedata.act_id_of(stage_id)
        )
        if maa_copilot.zone_is_unopened(roster, stage_id):
            excluded.append({"stage": code, "reason": "zone_unopened", "detail": ""})
            continue
        modes = maa_copilot.ledger_pending_modes(
            ledger,
            roster,
            code,
            stage_id,
            maa_clearing.required_modes(
                code,
                prefix,
                config,
                has_raid=maa_copilot.stage_has_raid(stage_id, index, layout),
            ),
        )
        if stage_id in skland_done:
            # 森空岛的区域进度能精确到「链上前 N 关」时，用户手打过的关也算过了。
            modes = [mode for mode in modes if mode != "normal"]
        if not modes:
            excluded.append({"stage": code, "reason": "cleared", "detail": ""})
            continue
        capped = maa_copilot.daily_capped_modes(ledger, code, modes, config, at)
        if capped:
            # 退避管的是「多久之后再试」，管不住「一天试几次」：2026-09-09 那两轮
            # 隔 30 分钟就把同一批关原样重打了一遍。到上限的模式一个都不排，
            # 整关留到明天——次日 `attempts_today()` 自然归零，不用清任何状态。
            excluded.append(
                {
                    "stage": code,
                    "reason": "daily_cap",
                    "detail": "；".join(
                        f"{maa_clearing.entry_label(maa_clearing.make_entry(code, mode))}"
                        f" 今天已尝试 {used} 次"
                        for mode, used in capped
                    ),
                }
            )
            continue
        if maa_clearing.minutes_since_failure(state, code, at) < retry_minutes:
            entry = (state.get("stage_state") or {}).get(code) or {}
            excluded.append(
                {"stage": code, "reason": "backoff", "detail": str(entry.get("last_error") or "")}
            )
            continue
        targets.append({"stage": code, "stage_id": stage_id, "modes": modes})
    return targets, excluded


# ---------------------------------------------------------------------------
# 2c 理智预算与排轮
# ---------------------------------------------------------------------------

def round_budget(
    config: Config, roster: dict[str, Any] | None, at: datetime
) -> tuple[int, int | None]:
    """`(可花理智, 估算出的当前理智)`。理智未知一律 0（fail-closed）。"""
    from maa_daily import attach_annihilation
    from maa_common import effective_plan

    last_run = check_schema(
        "last_run.json", load_json(LAST_RUN_PATH, {}), LAST_RUN_SCHEMA_VERSION, strict=False
    )
    plan = attach_annihilation(
        effective_plan(at), at, last_run if isinstance(last_run, dict) else {}
    )
    snapshot = (roster or {}).get("sanity")
    sanity = maa_copilot.estimated_sanity(
        snapshot if isinstance(snapshot, dict) else {}, at
    )
    return maa_clearing.sanity_budget(sanity, plan, config), sanity


def trim_unreachable(
    items: list[dict[str, Any]],
    ledger: maa_copilot.Ledger,
    roster: dict[str, Any] | None,
    index: dict[str, Any],
) -> tuple[list[dict[str, Any]], str]:
    """只留下这一轮**够得着**的条目，返回 `(留下的, 第一条被截掉的原因)`。

    够不着 = 前置里有教学关、或有一关没过也没排（多半是没作业）。解锁是一条链，
    这种条目送到 worker 也只会被 `plan_segments()` 截掉——但游戏已经白开了一趟。
    """
    layout = maa_gamedata.load_layout()
    cleared = maa_copilot.ledger_cleared_stage_ids(ledger, index)
    for item in items:
        cleared |= maa_gamedata.skland_cleared(
            layout, roster, maa_gamedata.act_id_of(str(item.get("stage_id") or ""))
        )
    segments, dropped = maa_clearing.plan_segments(items, layout, cleared)
    kept = {
        id(entry) for segment in segments if segment["kind"] == "copilot"
        for entry in segment["items"]
    }
    return [item for item in items if id(item) in kept], (dropped[0][1] if dropped else "")


def cost_lookup(config: Config, index: dict[str, Any]):
    """条目 → 理智消耗。突袭条目按**普通关名**查（不变量 #34）。

    两级查表，仍然 fail-closed：先问上游 `stages.json`
    （`maa_copilot.stage_sanity_cost()`），它拿不到就问一图流 `stage/info`
    的**本地缓存**（`maa_farming.stage_ap_cost()`）。第二级是为 **EX 关**加的：
    上游 `stages.json` 里根本没有 `XX-EX-n` 的条目（步骤 2 留的坑），
    以前这类条目一律算不出理智、直接被排轮丢掉（不变量 #28）。
    两处都查不到就还是 `None`——**不猜**。
    """

    def cost_of(entry: str) -> int | None:
        stage, _mode = maa_clearing.split_entry(entry)
        resolved = maa_copilot.resolve_copilot_stage(stage, index)
        if resolved is None:
            return None
        cost = maa_copilot.stage_sanity_cost(resolved[0], resolved[1], config)
        if cost is not None:
            return cost
        try:
            cost = maa_farming.stage_ap_cost(resolved[0], config)
        except Exception:  # noqa: BLE001 — (c) 兜底查表不该让整轮排程崩掉
            cost = None
        # 第三级：游戏数据缓存（`maa_gamedata`），EX 关的理智只有这里有。
        return cost if cost is not None else maa_gamedata.ap_cost(
            maa_gamedata.load_layout(), resolved[0]
        )

    return cost_of


def _entry_list(targets: list[dict[str, Any]]) -> list[str]:
    """目标集合 → 有序条目表：每关先 `normal` 后 `raid`。"""
    return [
        maa_clearing.make_entry(target["stage"], mode)
        for target in targets
        for mode in target["modes"]
    ]


def build_round(
    config: Config,
    state: dict[str, Any],
    targets: list[dict[str, Any]],
    index: dict[str, Any],
    roster: dict[str, Any] | None,
    at: datetime,
) -> tuple[list[dict[str, Any]], str, str]:
    """排出这一轮：`(条目, 预计开始时刻, 说明)`。

    排得满就现在打；排不满（理智不够）就只排**第一条**并算出它的 `ready_at`——
    多排也没用，理智恢复到能打第二条时早就是下一 tick 了。
    搜不到作业的关就地记账退避，并把它从这一轮剔掉后重排（D12：绝不降级）。
    """
    cost_of = cost_lookup(config, index)
    budget, sanity = round_budget(config, roster, at)
    remaining = list(targets)
    searched = 0
    while remaining and searched < MAX_SEARCHES_PER_TICK:
        plan = maa_clearing.plan_round(_entry_list(remaining), budget, cost_of)
        # 排不满时只排**第一个理智算得出来的**条目：理智算不出来的关（EX 还没进
        # `stages.json`）排进去只会在 worker 里立刻被复核拒掉，每 tick 白发一张卡。
        picked = plan["entries"] or [
            entry for entry in _entry_list(remaining) if cost_of(entry) is not None
        ][:1]
        if not picked:
            return [], "", ""
        stages: list[str] = []
        for entry in picked:
            stage, _mode = maa_clearing.split_entry(entry)
            if stage not in stages:
                stages.append(stage)
        entries: list[dict[str, Any]] = []
        dropped = ""
        for target in remaining:
            if target["stage"] not in stages:
                continue
            candidate = target.get("candidate")
            if candidate is None:
                searched += 1
                candidate, reason, gaps = maa_copilot.pick_perfect_candidate(
                    target["stage"], target["stage_id"], config, roster
                )
                if candidate is None:
                    maa_clearing.record_stage_failure(
                        state,
                        target["stage"],
                        kind="op",
                        detail=reason,
                        at=at,
                        gaps=gaps,
                    )
                    dropped = target["stage"]
                    break
                target["candidate"] = candidate
            for entry in picked:
                stage, mode = maa_clearing.split_entry(entry)
                if stage != target["stage"]:
                    continue
                entries.append(
                    {
                        "stage": stage,
                        "stage_id": target["stage_id"],
                        "mode": mode,
                        "candidate": candidate,
                        "sanity_cost": cost_of(entry),
                    }
                )
        if dropped:
            remaining = [t for t in remaining if t["stage"] != dropped]
            continue
        if not entries:
            return [], "", ""
        for target in remaining:
            if target["stage"] in stages:
                maa_clearing.clear_stage_failure(state, target["stage"])
        if plan["entries"]:
            return entries, at.isoformat(), ""
        # 预算一条都排不满：把第一条排到理智够的时刻（D11）。
        preflight = maa_copilot.sanity_preflight(
            roster, entries[0].get("sanity_cost"), at
        )
        ready_at = str(preflight.get("ready_at") or "")
        note = (
            f"当前理智 {sanity if sanity is not None else '未知'}，"
            f"不足以打 {entries[0]['stage']}，到点自动开跑。"
            if ready_at
            else "理智不足且算不出恢复时刻，下一 tick 再看。"
        )
        return entries[:1], ready_at, note
    return [], "", ""


# ---------------------------------------------------------------------------
# 派发闸门
# ---------------------------------------------------------------------------
# 闸门本身住在 `maa_action.dispatch_blocker()`（不变量 #13 / #36：只有一份实现），
# 自动与手动两条路共用。这里只负责「被挡了怎么记状态」。


def _dispatch(state: dict[str, Any], token: str, config: Config, at: datetime) -> str:
    """派发一轮；返回状态说明。"""
    blocker = maa_action.dispatch_blocker(config, str(state.get("scheduled_at") or ""), at)
    if blocker:
        if maa_clearing.should_notify(state, "dispatch_blocked", blocker):
            print(f"activity watch: 本轮暂不派发（{blocker}）", flush=True)
        return "scheduled"
    maa_clearing.clear_notification(state, "dispatch_blocked")
    with state_lock():
        search = load_json(_search_path(token), None)
        if not isinstance(search, dict) or search.get("status") != "scheduled":
            return "scheduled"
        search["status"] = "queued"
        search["execution_requested_at"] = at.isoformat()
        atomic_write_json(_search_path(token), search)
    maa_action.dispatch_batch(token)
    return "dispatched"


# ---------------------------------------------------------------------------
# 开打前环境故障的当日上限
# ---------------------------------------------------------------------------
# `daily_cap` 按「(关, 模式) 的记账」数，而开打前就失败的轮一关都没进、不记账，
# 永远数不到上限。这里另记一本按天的流水账，到上限当天不再排。

DEFAULT_PREFIGHT_FAILURE_CAP = 2


def _prefight_cap(config: Config) -> int:
    try:
        return max(1, int(config.get(
            "auto_copilot_max_prefight_failures_per_day", DEFAULT_PREFIGHT_FAILURE_CAP
        )))
    except (TypeError, ValueError):
        return DEFAULT_PREFIGHT_FAILURE_CAP


def _count_prefight_failure(
    config: Config, state: dict[str, Any], detail: str, at: datetime
) -> None:
    today = at.date().isoformat()
    record = state.get("prefight_failures")
    if not isinstance(record, dict) or record.get("date") != today:
        record = {"date": today, "count": 0}
    record["count"] = int(record.get("count") or 0) + 1
    record["last_error"] = detail[:400]
    state["prefight_failures"] = record
    cap = _prefight_cap(config)
    if record["count"] == cap:
        # 先落状态再发：Discord 挂了不能让下一 tick 重复计数。
        _save(state, at)
        _notify(
            config,
            "⛔ 自动作业今天不再排轮",
            f"开打前连续失败 {record['count']} 次（还没进关、没花理智）。"
            f"明天自动恢复；修好后想立刻恢复，说「恢复自动作业」。\n最近一次：{detail[:600]}",
            0xED4245,
        )


def _prefight_blocked(config: Config, state: dict[str, Any], at: datetime) -> str:
    record = state.get("prefight_failures")
    if not isinstance(record, dict) or record.get("date") != at.date().isoformat():
        return ""
    if int(record.get("count") or 0) < _prefight_cap(config):
        return ""
    return f"今天开打前已失败 {record['count']} 次：{record.get('last_error', '')}"[:400]


# ---------------------------------------------------------------------------
# 上线、上游适配、截止提醒（2026-12-02）
# ---------------------------------------------------------------------------

# 提醒都发在北京时间 20:00：晚场 22:00 之前，人一般醒着、还来得及打。
REMINDER_HOUR = 20
# 一条提醒最多列几关，再多只写数量（Bark 显示不下）。
CODES_SHOWN = 5
RESOURCE_CHECK_INTERVAL = timedelta(hours=1)
RESOURCE_FAIL_NOTIFY_AFTER = timedelta(hours=6)


def _parse_iso(text: str) -> datetime | None:
    try:
        moment = datetime.fromisoformat(text)
    except ValueError:
        return None
    return moment if moment.tzinfo is not None else None


def _codes_text(codes: list[str]) -> str:
    shown = "、".join(codes[:CODES_SHOWN])
    return shown if len(codes) <= CODES_SHOWN else f"{shown}…（共 {len(codes)} 关）"


def current_target(snapshot: dict[str, Any], at: datetime) -> dict[str, str] | None:
    """当期活动：游戏数据优先（活动一开就有），读不到才用 MaaCore 的活动视图。

    两边拼出来的 key 格式相同（`maa_gamedata.activity_entry()`），账本不会因为换来源被归档。
    """
    entry = maa_plan_card.gamedata_activity(at)
    if entry is not None:
        return {"title": entry["title"], "stage": "", "key": entry["key"]}
    return maa_plan_card.activity_target(snapshot)


def _launch_text(config: Config, key: str, at: datetime) -> tuple[str, list[str]]:
    """上线推送的截止与适配那两句，和已适配的关（记进 `adapted`，免得下一 tick 再推一遍）。"""
    adaptation = maa_plan_card.activity_adaptation(config, at)
    if adaptation is None or adaptation["key"] != key:
        return "", []
    supported = list(adaptation["supported"])
    lines = [
        f"关卡开放到 {adaptation['end']:%m-%d %H:%M}，"
        f"商店兑换到 {adaptation['reward_end']:%m-%d %H:%M}。",
        f"MAA 已支持 {len(supported)}/{len(adaptation['codes'])} 关。"
        if supported
        else "这期的关还不能自动前往，可以在 App 里手动抄作业；能自动前往了再通知你。",
    ]
    return "\n".join(lines), supported


def _start_activity(
    config: Config, state: dict[str, Any], target: dict[str, str], at: datetime
) -> dict[str, Any]:
    """换了一期活动：收掉上一轮、归档账本、新开状态、发上线推送。返回新状态。"""
    _supersede_round(str(state.get("batch_token") or ""), config)
    _ledger, note = maa_copilot.ensure_ledger(target["key"])
    launch, supported = _launch_text(config, target["key"], at)
    fresh = {
        "activity_key": target["key"],
        "activity_title": target["title"],
        "prefix": maa_copilot._activity_prefix(target["key"]),
        "status": "searching",
        "stage_state": {},
        "notified": {},
        "adapted": supported,
        "reminders": state.get("reminders") if isinstance(state.get("reminders"), dict) else {},
    }
    # 先落状态再发消息：Discord 挂了不能让下一 tick 把「换活动」重放一遍
    # （归档已经做过了，重放只会多发一条通知）。
    _save(fresh, at)
    intro = (
        "自动作业已暂停，不会自动排轮；可以在 App 里手动选关。"
        if maa_copilot.auto_pause_state()
        else "开始自动匹配上游写了导航定义的关（普通 + 突袭），排到就静默执行、跑完发战报。"
    )
    body = "\n".join(part for part in (launch, intro, f"{note}。" if note else "") if part)
    _notify(config, f"🆕 {target['title']} 已上线", body, 0x5865F2)
    return fresh


def _adaptation_push(
    config: Config, state: dict[str, Any], adaptation: dict[str, Any] | None, at: datetime
) -> None:
    """MAA 上游每适配一批当期活动关，推一次（用户 2026-12-02 定：每新增一批推一次）。"""
    if adaptation is None or adaptation["key"] != state.get("activity_key"):
        return
    supported = list(adaptation["supported"])
    known = state.get("adapted")
    state["adapted"] = supported
    if not isinstance(known, list):
        return  # 部署时这期已经开着：只记底，不补发
    new = [code for code in supported if code not in known]
    if not new:
        return
    left = list(adaptation["unadapted"])
    _save(state, at)
    title = (
        f"✅ MAA 已支持「{adaptation['name']}」全部 {len(supported)} 关"
        if not left
        else f"✅ MAA 新支持「{adaptation['name']}」{len(new)} 关"
    )
    body = f"新支持：{_codes_text(new)}。" + (f"\n还要手动抄：{_codes_text(left)}。" if left else "")
    _notify(config, title, body + "\n自己打完一遍后，剩下的可以交给 MAA 抄作业。", 0x57F287)


def _resource_record(state: dict[str, Any]) -> dict[str, Any]:
    record = state.get("resource_check")
    if not isinstance(record, dict):
        record = {}
    state["resource_check"] = record
    return record


def _resource_ok(state: dict[str, Any], record: dict[str, Any]) -> None:
    for key in ("failing_since", "last_error"):
        record.pop(key, None)
    maa_clearing.clear_notification(state, "resource_check")


def _resource_failed(
    config: Config, state: dict[str, Any], record: dict[str, Any], error: str, at: datetime
) -> None:
    """资源检查失败：单次不吭声，连续失败超过 6 小时才发一条静默推送（同一原因只发一次）。"""
    record.setdefault("failing_since", at.isoformat())
    record["last_error"] = error[:300]
    since = _parse_iso(str(record["failing_since"])) or at
    if at - since >= RESOURCE_FAIL_NOTIFY_AFTER and maa_clearing.should_notify(
        state, "resource_check", error[:80]
    ):
        hours = int((at - since).total_seconds() // 3600)
        _notify(
            config,
            f"⚠️ 游戏资源已连续 {hours} 小时没更新成",
            f"{error[:300]}\n不影响早晚场：开打时 MAA 会自己再拉一次。",
            0x99AAB5,
        )


def _resource_check(
    config: Config, state: dict[str, Any], adaptation: dict[str, Any] | None, at: datetime
) -> bool:
    """当期活动还有关没适配时，每小时看一次 MaaResource 有没有新提交，有就拉。返回拉没拉到新的。

    只在没有场次要开（`update_gate()`）、游戏没在跑时拉；`run.lock` 被占着就跳过下次再来。
    只拉 MaaCore + 资源（`include_cli=False`）。
    """
    if adaptation is None or not adaptation["unadapted"]:
        state.pop("resource_check", None)
        return False
    record = _resource_record(state)
    last = _parse_iso(str(record.get("checked_at") or ""))
    if last is not None and at - last < RESOURCE_CHECK_INTERVAL:
        return False
    if maa_upstream.update_gate(config, at) or maa_playcover.game_is_online(config)[0]:
        return False
    record["checked_at"] = at.isoformat()
    remote, error = maa_upstream.resource_remote_head(config)
    pulled = bool(remote) and remote != maa_upstream.resource_head()
    if pulled:
        result = maa_upstream.run_update(config, "activity_watch", at, include_cli=False)
        if result.get("status") == "skipped":
            record.pop("checked_at", None)
            return False
        error = "" if result.get("ok") else str(result.get("detail") or "资源更新失败")[-300:]
    elif not error:
        nav_sync = maa_upstream.sync_activity_stage_nav(config, at)
        pulled = bool(nav_sync.get("changed"))
    if error:
        _resource_failed(config, state, record, error, at)
        return False
    _resource_ok(state, record)
    return pulled


def _upstream_tick(
    config: Config, state: dict[str, Any], index: dict[str, Any], at: datetime
) -> dict[str, Any]:
    """每 tick：有关没适配就按小时查上游资源，再看有没有新适配的关要推。返回（可能刷新过的）关卡索引。"""
    adaptation = maa_plan_card.activity_adaptation(config, at, index=index)
    if _resource_check(config, state, adaptation, at):
        index = maa_copilot.load_stage_index(config)
        adaptation = maa_plan_card.activity_adaptation(config, at, index=index)
    _adaptation_push(config, state, adaptation, at)
    return index


def reminder_plan(entry: dict[str, Any]) -> list[tuple[str, datetime, datetime]]:
    """一期活动的截止提醒：`[(id, 发送时刻, 截止时刻)]`，id 以 `stage_` / `shop_` 开头。

    游戏日 04:00 换日，「最后一晚」= 截止前那个游戏日的 20:00；「剩 3 天」= 再往前两天。
    商店那两条：关卡关闭那天 20:00（商店开始倒数）和商店最后一晚。早于活动开始的不发。
    """
    def evening(day: Any) -> datetime:
        return datetime.combine(day, time(REMINDER_HOUR), BEIJING)

    stage_day = (entry["end"] - timedelta(hours=4)).date()
    shop_day = (entry["reward_end"] - timedelta(hours=4)).date()
    plan = [
        ("stage_3d", evening(stage_day - timedelta(days=2)), entry["end"]),
        ("stage_last", evening(stage_day), entry["end"]),
    ]
    if entry["reward_end"] > entry["end"]:
        plan += [
            ("shop_open", evening(stage_day + timedelta(days=1)), entry["reward_end"]),
            ("shop_last", evening(shop_day), entry["reward_end"]),
        ]
    return [item for item in plan if item[1] >= entry["start"]]


def due_reminder(
    entry: dict[str, Any], sent: list[str], at: datetime
) -> tuple[str | None, list[str]]:
    """此刻该发哪一条（同一类只发最新到点的那条），以及要记成已发的 id。"""
    due = [
        (reminder_id, send_at)
        for reminder_id, send_at, deadline in reminder_plan(entry)
        if send_at <= at < deadline and reminder_id not in sent
    ]
    pick: str | None = None
    for kind in ("stage_", "shop_"):
        same = [item for item in due if item[0].startswith(kind)]
        if same:
            pick = max(same, key=lambda item: item[1])[0]
            break
    return pick, [reminder_id for reminder_id, _send_at in due if pick and reminder_id.split("_")[0] == pick.split("_")[0]]


def unfinished_codes(config: Config, entry: dict[str, Any], at: datetime) -> list[str]:
    """这期还没打完的关：已适配的按抄作业一览（含突袭），没适配的按森空岛区域进度（只有普通）。"""
    rows, _in_activity = maa_plan_card.copilot_card_stages(config, at)
    status = {row["stage"]: row["status"] for row in rows}
    layout = maa_gamedata.load_layout()
    roster = maa_copilot.load_roster()
    acts = {maa_gamedata.act_id_of(stage_id) for stage_id in entry["codes"].values()}
    skland = set().union(*(maa_gamedata.skland_cleared(layout, roster, act) for act in acts))
    codes = maa_copilot.activity_stage_codes({"codes": entry["codes"]}, entry["family"])
    return [
        code for code in codes
        if status.get(code) != "cleared" and (code in status or entry["codes"][code] not in skland)
    ]


def _reminder_message(
    config: Config, entry: dict[str, Any], reminder_id: str, at: datetime
) -> tuple[str, str, str]:
    """`(标题, 正文, Bark 级别)`。最后一晚的两条是加急。"""
    name, end, shop = entry["name"], entry["end"], entry["reward_end"]
    if reminder_id.startswith("shop_"):
        if reminder_id == "shop_last":
            return f"⏰ 「{name}」商店今晚截止", f"商店兑换 {shop:%m-%d %H:%M} 截止，别忘了把代币换完。", "timeSensitive"
        left = (shop - at).days + 1
        return f"🛒 「{name}」关卡已关闭，商店还剩 {left} 天", f"商店兑换 {shop:%m-%d %H:%M} 截止。", "active"
    unfinished = unfinished_codes(config, entry, at)
    body = (f"还没打完：{_codes_text(unfinished)}。" if unfinished else "关卡都打完了。") + (
        f"\n商店兑换到 {shop:%m-%d %H:%M}。" if shop > end else ""
    )
    if reminder_id == "stage_last":
        return f"⏰ 「{name}」今晚是最后一晚", f"关卡 {end:%m-%d %H:%M} 关闭。{body}", "timeSensitive"
    return f"⏳ 「{name}」还剩 3 天", f"关卡 {end:%m-%d %H:%M} 关闭。{body}", "active"


def _deadline_reminders(config: Config, state: dict[str, Any], at: datetime) -> None:
    """活动截止提醒（关卡和商店各两条），按游戏数据的起止算；监控停在空闲时也照发。

    已发的记在 `reminders[活动 id]`，过了商店截止的活动从记录里删掉。先落状态再发。
    """
    entries = maa_gamedata.open_activities(maa_gamedata.load_layout(), at, until="reward_end")
    record = state.get("reminders")
    if not isinstance(record, dict):
        record = {}
    state["reminders"] = {act: sent for act, sent in record.items() if any(e["id"] == act for e in entries)}
    for entry in entries:
        sent = list(state["reminders"].get(entry["id"]) or [])
        pick, mark = due_reminder(entry, sent, at)
        if pick is None:
            continue
        state["reminders"][entry["id"]] = sent + mark
        _save(state, at)
        title, body, level = _reminder_message(config, entry, pick, at)
        _notify(config, title, body, 0xFEE75C, level=level)


# ---------------------------------------------------------------------------
# 一 tick
# ---------------------------------------------------------------------------

# 新活动刚上线时游戏数据缓存里还没有它：缓存缺关就提前重抓，但一小时最多一次。
GAMEDATA_MISSING_RETRY = timedelta(hours=1)


def _refresh_gamedata(
    config: Config,
    state: dict[str, Any],
    index: dict[str, Any],
    prefix: str,
    at: datetime,
) -> None:
    """一天一次（或缺当期关时一小时一次）重抓游戏数据；抓不到只通知、不挡排轮。"""
    layout = maa_gamedata.load_layout()
    missing = any(
        maa_gamedata.stage_info(layout, str(index.get("codes", {}).get(code) or "")) is None
        for code in maa_copilot.activity_stage_codes(index, prefix)
    )
    age = maa_gamedata.layout_age(layout, at)
    force = missing and (age is None or age >= GAMEDATA_MISSING_RETRY)
    _layout, error = maa_gamedata.refresh_layout(config, force=force)
    if error:
        print(error, file=sys.stderr)
        if maa_clearing.should_notify(state, "gamedata", error):
            _notify(
                config,
                "⚠️ 游戏数据没抓到",
                f"{error}\n先用旧缓存排轮；缓存里没有的关（新活动刚上线时）这一轮不排。",
                0xFEE75C,
            )
    else:
        maa_clearing.clear_notification(state, "gamedata")


def _reachable_targets(
    targets: list[dict[str, Any]],
    ledger: maa_copilot.Ledger,
    roster: dict[str, Any] | None,
    index: dict[str, Any],
) -> tuple[list[dict[str, Any]], str]:
    """目标集合按 `trim_unreachable()` 截到够得着的部分（模式逐个保留）。"""
    items = [
        {"stage": target["stage"], "stage_id": target["stage_id"], "mode": mode}
        for target in targets
        for mode in target["modes"]
    ]
    kept, reason = trim_unreachable(items, ledger, roster, index)
    keep = {(item["stage"], item["mode"]) for item in kept}
    trimmed = []
    for target in targets:
        modes = [mode for mode in target["modes"] if (target["stage"], mode) in keep]
        if modes:
            trimmed.append({**target, "modes": modes})
    return trimmed, reason


def run_once() -> dict[str, Any]:
    config = load_config()
    state = load_json(WATCH_PATH, {})
    if not isinstance(state, dict):
        raise RuntimeError("activity_watch.json 格式错误")
    state.pop("probe_error", None)
    now = now_beijing()
    # 游戏数据先刷新再认活动：新活动随客户端更新进游戏数据，监控要靠它认出「上线了」。
    # 也和自动作业解耦（2026-11-07）：它是抄作业页 / 手动抄作业判「能不能导航」的依据。
    index = maa_copilot.load_stage_index(config)
    _refresh_gamedata(config, state, index, str(state.get("prefix") or ""), now)
    _deadline_reminders(config, state, now)
    snapshot = maa_plan_card.query_activity_snapshot(config)
    target = current_target(snapshot, now)

    if target is None:
        return _go_idle(config, state, snapshot, now)

    maa_plan_card.persist_activity_snapshot(config, snapshot)
    state.pop("empty_observations", None)

    if state.get("activity_key") != target["key"]:
        state = _start_activity(config, state, target, now)

    prefix = str(state.get("prefix") or maa_copilot._activity_prefix(target["key"]))
    # 上游适配推送、资源检查不看自动作业暂没暂停。
    index = _upstream_tick(config, state, index, now)

    token = str(state.get("batch_token") or "")
    if token:
        search = load_json(_search_path(token), None)
        status = str(search.get("status") or "") if isinstance(search, dict) else "missing"
        if status == "executing":
            state["status"] = "running"
            return _save(state, now)
        if status == "queued":
            restored = maa_copilot.recover_stale_dispatch(token, search)  # type: ignore[arg-type]
            if restored is None:
                state["status"] = "dispatched"
                return _save(state, now)
            _notify(
                config,
                "⚠️ 自动作业未启动，已放回排程",
                str(restored.get("last_prepare_error") or ""),
                0xFEE75C,
            )
            status = "scheduled"
        if status == "scheduled":
            if maa_copilot.auto_pause_state():
                _supersede_round(token, config)
                state.pop("batch_token", None)
                state.pop("scheduled_at", None)
                state["status"] = "paused"
                return _save(state, now)
            state["status"] = _dispatch(state, token, config, now)
            return _save(state, now)
        # 终态（executed / execution_failed / canceled / superseded / failed / missing）：
        # 这一轮结束了，下面按最新记账重新排。
        if isinstance(search, dict) and search.get("prefight_error"):
            _count_prefight_failure(config, state, str(search["prefight_error"]), now)
        state.pop("batch_token", None)
        state.pop("scheduled_at", None)

    if maa_copilot.auto_pause_state():
        state["status"] = "paused"
        return _save(state, now)
    blocked = _prefight_blocked(config, state, now)
    if blocked:
        state["status"] = "blocked"
        state["blocked_reason"] = blocked
        return _save(state, now)
    state.pop("blocked_reason", None)

    ledger, _note = maa_copilot.ensure_ledger(target["key"])
    roster = maa_copilot.load_roster()
    targets, excluded = collect_targets(
        config, state, prefix, index, ledger, roster, now
    )
    if targets:
        # 森空岛只在「有未执行的关」的 tick 刷新：练度与 zone 进度决定这一轮排什么，
        # 拿一份 7 天前的快照排轮会漏关也会重抄。
        try:
            import maa_skland

            maa_skland.refresh_roster()
        except Exception as exc:  # noqa: BLE001 — (a) 森空岛读不到就停排并告警（网络 / 鉴权 / 解析，失败形态不定）
            # **读不到就不排**（fail-closed）。以前是「沿用缓存照排」：2026-10-11
            # 森空岛过期一个月，缓存里根本没有当期活动的 zone 进度，YW-4 没解锁也
            # 被排上，每 15 分钟开一次游戏。登录过期由计划卡每天提醒一次
            # （`maa_skland.daily_health_check()`），这里只在原因变化时发一条。
            detail = f"{type(exc).__name__}: {exc}"
            print(f"森空岛刷新失败，本轮不排：{detail}", file=sys.stderr)
            if maa_clearing.should_notify(state, "skland", detail):
                _notify(
                    config,
                    "⛔ 自动作业暂停排轮：森空岛读取失败",
                    f"读不到练度与活动进度，不知道哪些关已解锁，先不排。\n{detail}",
                    0xED4245,
                )
            state["status"] = "blocked"
            state["blocked_reason"] = "森空岛读取失败"
            state["excluded"] = excluded[:40]
            return _save(state, now)
        maa_clearing.clear_notification(state, "skland")
        roster = maa_copilot.load_roster()
        targets, excluded = collect_targets(
            config, state, prefix, index, ledger, roster, now
        )

    if not targets:
        state["status"] = "done"
        state["excluded"] = excluded[:40]
        return _save(state, now)

    targets, chain_block = _reachable_targets(targets, ledger, roster, index)
    if chain_block and not targets:
        # 链上有一关挡着（教学关、没作业的关）：这一轮什么都打不了。原因变了才通知。
        if maa_clearing.should_notify(state, "chain_block", chain_block):
            _notify(config, "⏸️ 自动作业卡在一关上", chain_block, 0x99AAB5)
        state["status"] = "waiting"
        state["blocked_reason"] = chain_block
        state["excluded"] = excluded[:40]
        return _save(state, now)
    maa_clearing.clear_notification(state, "chain_block")

    entries, scheduled_at, note = build_round(
        config, state, targets, index, roster, now
    )
    entries, _late_block = trim_unreachable(entries, ledger, roster, index)
    if not entries:
        state["status"] = "waiting"
        state["excluded"] = excluded[:40]
        return _save(state, now)

    token = maa_action.new_round_token()
    maa_copilot.ensure_private_dirs()
    atomic_write_json(
        _search_path(token),
        {
            "token": token,
            "status": "scheduled",
            "source": "activity-watch",
            "activity_key": target["key"],
            "activity_title": target["title"],
            "entries": entries,
            "scheduled_at": scheduled_at,
            "created_at": now.isoformat(),
            "expires_at": (now + maa_copilot.SEARCH_TTL).isoformat(),
            "message_id": None,
        },
    )
    message_id = maa_action.publish_round(
        token,
        entries,
        config,
        title="🤖 自动作业已排程",
        scheduled_at=scheduled_at,
        note=note,
        pause_button=True,
    )
    with state_lock():
        search = load_json(_search_path(token), None)
        if isinstance(search, dict):
            search["message_id"] = message_id
            atomic_write_json(_search_path(token), search)
    state["batch_token"] = token
    state["scheduled_at"] = scheduled_at
    state["excluded"] = excluded[:40]
    state["status"] = _dispatch(state, token, config, now)
    return _save(state, now)


def _go_idle(
    config: Config,
    state: dict[str, Any],
    snapshot: dict[str, Any],
    now: datetime,
) -> dict[str, Any]:
    """活动结束：连续两次空快照才真的收摊（不变量 #20）。

    不再推「活动已结束」（用户 2026-12-02：事后通知没用，截止前的提醒才有用）；
    只有真收掉了一轮还没打完的条目，才静默说一声。截止提醒的记录留着（商店还在倒数）。
    """
    retired = ""
    if state.get("activity_key"):
        empty_observations = int(state.get("empty_observations") or 0) + 1
        if empty_observations < EMPTY_OBSERVATIONS_BEFORE_IDLE:
            state["empty_observations"] = empty_observations
            return _save(state, now)
        if _supersede_round(str(state.get("batch_token") or ""), config):
            retired = str(state.get("activity_title") or "当前活动")
    maa_plan_card.persist_activity_snapshot(config, snapshot)
    reminders = state.get("reminders") if isinstance(state.get("reminders"), dict) else {}
    idle = _save({"activity_key": "", "status": "idle", "reminders": reminders}, now)
    # 先落状态：Discord 失败不能让下一 tick 重放一次作废。
    if retired:
        _notify(
            config,
            "🏁 活动结束，没打完的一轮已收起",
            f"{retired} 已结束；排好还没开打的一轮已作废。本地记账保留，下个活动上线时会归档。",
            0x99AAB5,
        )
    return idle


def main() -> int:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    with WATCH_LOCK_PATH.open("a+", encoding="utf-8") as lock_file:
        os.chmod(WATCH_LOCK_PATH, 0o600)
        try:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return 0
        try:
            run_once()
            return 0
        except Exception as exc:  # noqa: BLE001 — (a) 进程顶层：失败去重后发 Discord 告警
            config = load_config()
            state = load_json(WATCH_PATH, {})
            if not isinstance(state, dict):
                state = {}
            error = f"{type(exc).__name__}: {exc}"[:500]
            if error != str(state.get("probe_error") or ""):
                _notify(config, "❌ MAA 活动监控失败", error, 0xED4245)
            state["probe_error"] = error
            state["updated_at"] = now_beijing().isoformat()
            atomic_write_json(WATCH_PATH, state)
            print(f"MAA 活动监控失败：{error}", file=sys.stderr)
            return 1


if __name__ == "__main__":
    raise SystemExit(main())
