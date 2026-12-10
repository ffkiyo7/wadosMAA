#!/usr/bin/env python3
"""Publish the two daily MAA plan cards (07:50 早场 / 21:50 晚场) and the
on-demand 抄作业 card, and maintain their persistent buttons."""

from __future__ import annotations

import re
import subprocess
import sys
from collections.abc import Sequence
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import maa_copilot
import maa_farming
import maa_notify
import maa_upstream
from maa_common import (
    BEIJING,
    BUTTONS_PATH,
    CONFIG_PATH,
    CONFIG_SCHEMA_VERSION,
    PLAN_PATH,
    PLAN_PHASES,
    PLAN_SCHEMA_VERSION,
    STATE_DIR,
    WATCH_PATH,
    Config,
    Plan,
    PlanPhase,
    atomic_write_json,
    check_schema,
    cleanup_old_threads,
    cleanup_run_files,
    discord_request,
    discord_token,
    effective_plan,
    is_plan_phase,
    load_config,
    load_json,
    maa_subprocess_env,
    medicine_label,
    now_beijing,
    plan_sessions,
    plan_stage_label,
    session_label,
    session_schedule,
    session_time,
    state_lock,
)
from maa_upstream import format_update_summary

BUTTON_PREFIX = "hermes:btn:maa:"
CARD_TITLE_PREFIX = "🌱 MAA 今日计划"
# 一天两张卡（D1）：早场卡跟随上游更新，晚场卡不跟。卡在开跑前
# `PLAN_CARD_LEAD_MINUTES` 发（默认 07:50 / 21:50），场次时间按 `config.session_schedule`。


def phase_title(phase: str) -> str:
    """「早场 08:00」。读不到配置时按默认时间写，标题不该拖垮整张卡。"""
    try:
        config: Config = load_config()
    except RuntimeError:
        config = {}
    return session_label(config, phase)


# MaaCore 的活动时间缓存（`maa activity` 按 etag 拉取的那份），地基事实 E。
DEFAULT_STAGE_ACTIVITY_PATH = (
    Path.home() / "Library" / "Caches" / "com.loong.maa" / "StageActivityV2.json"
)
ACTIVITY_LINE_RE = re.compile(
    r"^\s*-\s+([A-Za-z0-9][A-Za-z0-9_-]{0,30}-\d{1,2})(?::|\s|$)"
)
SIDE_STORY_SECTION = "Opening side story stages:"
OPENING_SECTION_PREFIX = "Opening "
SUPPLY_STAGES: tuple[tuple[str, str, str, frozenset[int]], ...] = (
    ("AP-5 · 红票", "AP-5", "采购凭证（红票）关卡", frozenset({0, 3, 5, 6})),
    ("CA-5 · 技能书", "CA-5", "技能概要关卡", frozenset({1, 2, 4, 6})),
    ("CE-6 · 龙门币", "CE-6", "龙门币关卡", frozenset({1, 3, 5, 6})),
    ("LS-6 · 作战记录", "LS-6", "作战记录关卡", frozenset(range(7))),
    ("SK-5 · 基建材料", "SK-5", "碳素与家具零件关卡", frozenset({0, 2, 4, 5})),
)


def select_phase(
    argv: list[str],
    at: datetime | None = None,
    cwd: Path | None = None,
) -> PlanPhase:
    """哪一场的卡：argv > **工作目录名** > 按北京时间的小时兜底。

    与 `maa_daily.select_phase()` 同一套做法——Hermes 的 `--script` 不支持 argv，
    cron 靠 `--workdir ~/.hermes/state/maa/{am,pm}` 传场次。
    """
    if len(argv) == 1 and is_plan_phase(argv[0]):
        return argv[0]
    if argv:
        raise ValueError("计划卡场次只接受 am 或 pm")
    marker = (cwd or Path.cwd()).name.lower()
    if is_plan_phase(marker):
        return marker
    return "am" if (at or now_beijing()).hour < 14 else "pm"


def activity_deadlines(
    path: Path | None = None,
) -> list[tuple[str, datetime]]:
    """当前活动的 `(名字, 截止时刻)`，时刻已换算成北京时间。

    数据来自 MaaCore 的 `StageActivityV2.json`（地基事实 E）：字段名带 `Utc`，
    但实际是 `TimeZone` 那个时区的本地时间，maa-cli 源码的注释也这么说。
    **文件不存在 / 解析失败 / 字段缺失一律返回空表，绝不抛**——
    卡片不该因为一条旁路信息整张消失（D-2 的教训）。
    """
    try:
        raw = load_json(path or DEFAULT_STAGE_ACTIVITY_PATH, None)
    except (OSError, ValueError):
        return []
    if not isinstance(raw, dict):
        return []
    side_stories = (raw.get("Official") or {}).get("sideStoryStage")
    if not isinstance(side_stories, dict):
        return []
    result: list[tuple[str, datetime]] = []
    for prefix, entry in side_stories.items():
        activity = entry.get("Activity") if isinstance(entry, dict) else None
        if not isinstance(activity, dict):
            continue
        try:
            offset = timezone(timedelta(hours=int(activity.get("TimeZone", 8))))
            expire = datetime.strptime(
                str(activity["UtcExpireTime"]), "%Y/%m/%d %H:%M:%S"
            ).replace(tzinfo=offset)
        except (KeyError, TypeError, ValueError):
            continue
        title = str(
            activity.get("Tip") or activity.get("StageName") or prefix
        )[:120]
        result.append((title, expire.astimezone(BEIJING)))
    result.sort(key=lambda item: item[1])
    return result


ACTIVITY_STAGE_RE = re.compile(r"^([A-Za-z]{1,8})-\d{1,2}$")


# 首页「当期活动」前置几个活动关：MaaCore 活动缓存按关号倒序列，前三个就是 21 理智的三张材料图。
ACTIVITY_FRONT_STAGES = 3


def _open_side_stories(
    path: Path | None = None, at: datetime | None = None
) -> list[dict[str, Any]] | None:
    """MaaCore 活动缓存里**此刻开放**的 SideStory，开始最晚的在前。

    每项 `title`（缓存的 Tip）、`family`（关卡前缀）、`start` / `expire`（北京时间）、`stages`
    （缓存里列的活动关，原顺序）。缓存在、但此刻没有开放的 → `[]`；缓存读不出来 → `None`。
    复刻条目（`SSReopen`）的前缀从它的关卡里取。
    """
    try:
        raw = load_json(path or DEFAULT_STAGE_ACTIVITY_PATH, None)
    except (OSError, ValueError):
        return None
    side_stories = (raw.get("Official") or {}).get("sideStoryStage") if isinstance(raw, dict) else None
    if not isinstance(side_stories, dict):
        return None
    moment = at or now_beijing()
    found: list[dict[str, Any]] = []
    for entry in side_stories.values():
        activity = entry.get("Activity") if isinstance(entry, dict) else None
        if not isinstance(activity, dict):
            continue
        try:
            offset = timezone(timedelta(hours=int(activity.get("TimeZone", 8))))
            start = datetime.strptime(
                str(activity["UtcStartTime"]), "%Y/%m/%d %H:%M:%S"
            ).replace(tzinfo=offset)
            expire = datetime.strptime(
                str(activity["UtcExpireTime"]), "%Y/%m/%d %H:%M:%S"
            ).replace(tzinfo=offset)
        except (KeyError, TypeError, ValueError):
            continue
        if not start <= moment < expire:
            continue
        stages = [
            str(stage.get("Value"))
            for stage in entry.get("Stages") or []
            if isinstance(stage, dict) and ACTIVITY_STAGE_RE.match(str(stage.get("Value") or ""))
        ]
        if not stages:
            continue
        found.append({
            "title": str(activity.get("Tip") or activity.get("StageName") or "当前活动")[:120],
            "family": ACTIVITY_STAGE_RE.match(stages[0]).group(1),  # type: ignore[union-attr]
            "start": start.astimezone(BEIJING),
            "expire": expire.astimezone(BEIJING),
            "stages": stages,
        })
    found.sort(key=lambda item: item["start"], reverse=True)
    return found


def cached_activity_key(
    path: Path | None = None, at: datetime | None = None
) -> str | None:
    """MaaCore 活动缓存里**此刻开放**的 SideStory 的 key（`标题|前缀`，同 `activity_target()`）。

    缓存在、但此刻没有开放的活动 → `""`；缓存读不出来 → `None`（调用方退回别的来源）。
    几个同时开放时取开始最晚的那个。
    """
    found = _open_side_stories(path, at)
    if found is None:
        return None
    return f"{found[0]['title']}|{found[0]['family']}" if found else ""


def gamedata_activity(at: datetime | None = None) -> dict[str, Any] | None:
    """游戏数据里此刻开放的活动（`maa_gamedata.activity_entry()`）；没有 → `None`。只读缓存。

    MAA 上游的活动列表要等人工收录，游戏数据随客户端更新就有：活动一开就认得出来，
    截止时间也从这里拿（2026-12-02 「星星不愿入睡」上线半天，MAA 列表里还没有它）。
    """
    import maa_gamedata

    found = maa_gamedata.open_activities(maa_gamedata.load_layout(), at)
    return found[0] if found else None


def current_activity(config: Config, at: datetime | None = None) -> dict[str, Any] | None:
    """首页「当期活动」：名字、起止和商店截止（北京时间 ISO）、前置的几个活动关。没有 → `None`。

    和 `current_activity_key()` 认同一期活动：游戏数据优先，读不到才看 MaaCore 缓存。
    前置关只有 MaaCore 缓存给（按掉落挑的那几张图），它还没收录这期就是空表。
    """
    configured = str(config.get("maa_activity_cache") or "").strip()
    found = _open_side_stories(Path(configured) if configured else None, at) or []
    entry = gamedata_activity(at)
    if entry is not None:
        front = next((item["stages"] for item in found if item["family"] == entry["family"]), [])
        return {
            "name": entry["name"],
            "start_at": entry["start"].isoformat(timespec="seconds"),
            "end_at": entry["end"].isoformat(timespec="seconds"),
            "reward_end_at": entry["reward_end"].isoformat(timespec="seconds"),
            "stages": front[:ACTIVITY_FRONT_STAGES],
        }
    if not found:
        return None
    best = found[0]
    name = re.sub(r"^\s*SideStory\s*", "", best["title"]) or best["title"]
    return {
        "name": name,
        "start_at": best["start"].isoformat(timespec="seconds"),
        "end_at": best["expire"].isoformat(timespec="seconds"),
        "reward_end_at": None,
        "stages": best["stages"][:ACTIVITY_FRONT_STAGES],
    }


def current_activity_key(config: Config, at: datetime | None = None) -> str:
    """抄作业认的「当期活动」，三级：游戏数据（活动一开就有）→ MaaCore 活动缓存 →
    `activity_watch.json`（那份只有活动监控在跑时才会更新）。

    游戏数据拼出来的 key 和 MaaCore 那份格式相同（`maa_gamedata.activity_entry()`），
    同一期活动换来源 key 不变。
    """
    entry = gamedata_activity(at)
    if entry is not None:
        return str(entry["key"])
    configured = str(config.get("maa_activity_cache") or "").strip()
    live = cached_activity_key(Path(configured) if configured else None, at)
    if live is not None:
        return live
    watch = load_json(WATCH_PATH, {})
    return str(watch.get("activity_key") or "") if isinstance(watch, dict) else ""


def activity_deadline_text(
    config: Config, at: datetime | None = None
) -> str:
    """计划卡 / 抄作业卡的「活动截止」一行；读不出来就是空串（调用方不显示这行）。"""
    moment = at or now_beijing()
    entry = gamedata_activity(moment)
    if entry is not None:
        deadlines = [(entry["title"], entry["end"])]
    else:
        configured = str(config.get("maa_activity_cache") or "").strip()
        deadlines = activity_deadlines(Path(configured) if configured else None)
    lines: list[str] = []
    for title, expire in deadlines:
        if expire <= moment:
            continue
        left = (expire - moment).total_seconds() / 86400
        lines.append(f"{title} · 截止 {expire:%m-%d %H:%M}（还剩 {left:.1f} 天）")
    return "\n".join(lines)[:1024]


def is_side_story_heading(line: str) -> bool:
    """The one place that decides whether a line *is* the side-story heading.

    ``activity_snapshot()`` gates on this exact predicate, so the gate and the
    parser can never disagree about what counts as a recognized heading.
    Indentation is load-bearing below the heading — it is what separates an
    activity title from its stage bullets — so a shifted heading is a format
    change, not something to normalize away.
    """
    return line.rstrip() == SIDE_STORY_SECTION


def is_section_heading(line: str) -> bool:
    """Any ``Opening …`` section heading the parser already knows how to end on."""
    return line.rstrip().startswith(OPENING_SECTION_PREFIX)


def parse_activity_events(output: str) -> list[dict[str, Any]]:
    """Return the currently open side stories and their recommended stages.

    ``maa activity`` prints one unindented bullet per activity and indented
    bullets for its navigation aliases and recommended farming stages.  Keep
    the human title as part of the observation identity: an original run and
    a rerun can reuse the same stage prefix but are different rotations.
    """
    events: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    in_side_stories = False
    for raw_line in output.splitlines():
        line = raw_line.rstrip()
        if is_side_story_heading(line):
            in_side_stories = True
            current = None
            continue
        if in_side_stories and is_section_heading(line):
            break
        if not in_side_stories:
            continue
        if line.startswith("- "):
            current = {"title": line[2:].strip()[:120], "stages": []}
            events.append(current)
            continue
        if current is None:
            continue
        match = ACTIVITY_LINE_RE.match(line)
        if match and match.group(1) not in current["stages"]:
            current["stages"].append(match.group(1))
    return [event for event in events if event["stages"]]


def activity_snapshot(output: str) -> dict[str, Any]:
    lines = output.splitlines()
    if not any(is_side_story_heading(line) for line in lines):
        # Three outcomes, and only the middle one may clear live state:
        #
        #   heading text present but never as a heading *line*  -> format
        #     changed under us (a decorated or reflowed heading).  The parser
        #     would silently yield zero events here, so fail loudly instead.
        #   no heading text, but some other recognized ``Opening …`` section
        #     -> the query succeeded during an activity gap.  Empty snapshot.
        #   nothing recognizable at all -> untrustworthy output.  Fail loudly.
        recognized_gap = SIDE_STORY_SECTION not in output and any(
            is_section_heading(line) for line in lines
        )
        if not recognized_gap:
            raise RuntimeError("maa activity 输出格式已变化：找不到活动关分区")
        return {
            "stages": [],
            "events": [],
            "all_supply_stages_open": all_supply_stages_open(output),
        }
    events = parse_activity_events(output)
    stages: list[str] = []
    for event in events:
        for stage in event["stages"]:
            if stage not in stages:
                stages.append(stage)
    return {
        "stages": stages,
        "events": events,
        "all_supply_stages_open": all_supply_stages_open(output),
    }


def activity_target(snapshot: dict[str, Any]) -> dict[str, str] | None:
    """Return MaaCore's first recommended stage and its rotation identity."""
    stages = snapshot.get("stages")
    if not isinstance(stages, list) or not stages:
        return None
    stage = str(stages[0])
    title = "当前活动"
    events = snapshot.get("events")
    if isinstance(events, list):
        for event in events:
            if not isinstance(event, dict):
                continue
            event_stages = event.get("stages")
            if isinstance(event_stages, list) and stage in event_stages:
                title = str(event.get("title") or title)[:120]
                break
    head, separator, tail = stage.rpartition("-")
    family = head if separator and tail.isdigit() else stage
    return {"title": title, "stage": stage, "key": f"{title}|{family}"}


def activity_target_is_current(
    snapshot: dict[str, Any], stage: str, observation_key: str
) -> bool:
    """Whether a prepared stage still belongs to the observed rotation.

    MaaCore may reorder the recommended farming stages without the activity
    itself changing.  Keep an existing card valid while its exact stage is
    still open and the title/family identity remains the same.
    """
    target = activity_target(snapshot)
    stages = snapshot.get("stages")
    return bool(
        target is not None
        and target["key"] == observation_key
        and isinstance(stages, list)
        and stage in stages
    )


def query_activity_snapshot(
    config: Config,
    *,
    timeout: float = 30,
) -> dict[str, Any]:
    """Read the live activity view from MaaCore or raise with its real error."""
    maa = str(config.get("maa_bin", "/opt/homebrew/bin/maa"))
    result = subprocess.run(
        [maa, "activity", "Official"],
        capture_output=True,
        text=True,
        check=False,
        timeout=timeout,
        env=maa_subprocess_env(config),
    )
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip()
        raise RuntimeError(f"活动关读取失败：{detail or result.returncode}")
    return activity_snapshot(f"{result.stdout}\n{result.stderr}")


def persist_activity_snapshot(
    config: Config, snapshot: dict[str, Any]
) -> None:
    """把活动快照写进 `config.json`，只动 `activity_stages` / `all_supply_stages_open`，删 `activity_events`。

    在 `state_lock()` 里重读磁盘上的 config 再改（照 `update_config()`），不拿内存里那份旧
    config 整份写回，免得冲掉用户刚存的设置（G8）。锁不可重入，调用方不得持 `state_lock()`。
    """
    stages = list(snapshot.get("stages", []))
    supply_open = bool(snapshot.get("all_supply_stages_open", False))
    with state_lock():
        current = check_schema("config.json", load_json(CONFIG_PATH, {}), CONFIG_SCHEMA_VERSION)
        if not isinstance(current, dict):
            raise RuntimeError("config.json 必须是 JSON object")
        current["activity_stages"] = stages
        current["all_supply_stages_open"] = supply_open
        current.pop("activity_events", None)
        atomic_write_json(CONFIG_PATH, current)
    config.update(
        {
            "activity_stages": stages,
            "all_supply_stages_open": supply_open,
        }
    )
    config.pop("activity_events", None)


def all_supply_stages_open(output: str) -> bool:
    """Detect MAA's Official-server resource-collection announcement."""
    return any("资源收集" in line for line in output.splitlines())


def current_supply_choices(
    config: Config,
    at: datetime | None = None,
) -> list[tuple[str, str, str]]:
    # Arknights' CN game day changes at 04:00 Beijing time, not at midnight.
    game_day = ((at or now_beijing()) - timedelta(hours=4)).weekday()
    show_all = bool(config.get("all_supply_stages_open", False))
    return [
        (label, stage, description)
        for label, stage, description, weekdays in SUPPLY_STAGES
        if show_all or game_day in weekdays
    ]


def refresh_activity_stages(config: Config) -> tuple[bool, str]:
    try:
        snapshot = query_activity_snapshot(config)
    except Exception as exc:  # noqa: BLE001 — (c) 活动关刷新失败写在卡上，沿用旧活动关
        return False, f"活动关读取异常：{type(exc).__name__}: {exc}"
    stages = list(snapshot.get("stages", []))
    persist_activity_snapshot(config, snapshot)
    return True, "、".join(stages) if stages else "当前无开放活动关"


def _discord_outlet(config: Config) -> tuple[str, str]:
    """可选的 Discord 出口：未配置频道或读不到 token 时返回空串，绝不阻断准备步骤。"""
    channel_id = str(config.get("channel_id", "")).strip()
    if not channel_id.isdigit():
        return "", ""
    try:
        token = discord_token()
    except Exception as exc:  # noqa: BLE001 — (c) 通知出口缺席不阻断计划卡准备步骤
        print(f"计划卡跳过 Discord 发卡（{exc}）", file=sys.stderr, flush=True)
        return "", ""
    return token, channel_id


def check_and_update_upstream(
    token: str,
    channel_id: str,
    config: Config,
) -> dict[str, Any]:
    """早场卡跟一次上游（#40）。更新本身在 `maa_upstream`（持 `run.lock`），失败发告警。"""
    result = maa_upstream.run_update(config, "plan_card")
    if result.get("status") == "failed":
        detail = str(result.get("detail") or "上游更新失败")
        maa_notify.notify(
            "❌ 上游更新失败",
            detail[-500:],
            level="timeSensitive",
            notification_id="upstream-update",
            url="wadosmaa://today",
        )
        if token and channel_id:
            try:
                discord_request(
                    token,
                    "POST",
                    f"/channels/{channel_id}/messages",
                    {
                        "embeds": [
                            {
                                "title": "❌ MAA 上游更新失败",
                                "description": f"```text\n{detail[-1500:]}\n```",
                                "color": 0xED4245,
                                "timestamp": now_beijing().isoformat(),
                            }
                        ],
                        "allowed_mentions": {"parse": []},
                    },
                )
            except Exception as exc:  # noqa: BLE001 — (c) 通知出口异常不阻断主流程（#63）
                print(f"上游更新失败 Discord 告警发送失败：{type(exc).__name__}: {exc}", file=sys.stderr)
    return result


def _button(
    label: str,
    custom_id: str,
    *,
    style: int = 2,
    disabled: bool = False,
) -> dict[str, Any]:
    return {
        "type": 2,
        "style": style,
        "label": label[:80],
        "custom_id": custom_id,
        "disabled": disabled,
    }


def _stage_choices(
    plan: Plan,
    config: Config,
) -> list[tuple[str, str, str]]:
    choices: list[tuple[str, str, str]] = [
        ("上次作战关卡", "", "沿用游戏内最近一次作战关卡"),
        ("1-7 · 固源岩", "1-7", "常用主线关卡"),
    ]
    choices.extend(current_supply_choices(config))
    activities = config.get("activity_stages", [])
    drops = stage_drops(config)
    # 代理失误暂停自动选的关照样列出来、照样能选（#70）：手动选一次就是重试入口。
    paused = maa_farming.proxy_paused(config) if isinstance(activities, list) and activities else {}
    if isinstance(activities, list):
        for item in activities:
            stage = str(item).strip()
            if stage and stage not in {value for _label, value, _desc in choices}:
                # 活动关的主掉落从上游 `stages.json` 现取，新活动自动跟随，不靠手工表。
                materials = "、".join((drops.get(stage) or {}).get("materials") or [])
                label = f"{stage} · {materials}" if materials else stage
                description = (
                    f"{paused[stage]}；重打三星后手动选它一次即恢复"
                    if stage in paused
                    else f"当前开放活动关卡{'（主掉落 ' + materials + '）' if materials else ''}"
                )
                choices.append((label, stage, description))
    selected = str(plan.get("stage", ""))
    if selected and selected not in {value for _label, value, _desc in choices}:
        choices.insert(1, (selected, selected, "当前计划关卡"))
    return choices[:25]


def _stage_select(
    plan: Plan,
    config: Config,
    registry: dict[str, dict[str, Any]],
    phase: PlanPhase,
) -> dict[str, Any]:
    # custom_id 带场次：万一旧卡的组件没收干净（`retire_old_plan_cards()` 是尽力而为），
    # 点它只会得到「未登记」，而不会把早场的选择悄悄写进晚场。
    custom_id = f"{BUTTON_PREFIX}{phase}:stage-select"
    selected = str(plan.get("stage", ""))
    select_args: dict[str, list[str]] = {}
    options: list[dict[str, Any]] = []
    for index, (label, stage, description) in enumerate(_stage_choices(plan, config)):
        value = f"choice:{index}"
        option: dict[str, Any] = {
            "label": label[:100],
            "value": value,
            "description": description[:100],
            "default": selected == stage,
            "emoji": {"name": "🎯" if selected == stage else "▫️"},
        }
        options.append(option)
        # 场次写死在登记表里，不从 Discord 直通（不变量 #8）。
        select_args[value] = ["plan", "set-stage", stage, phase]
    registry[custom_id] = {
        "kind": "exec",
        "script": "maa_action.py",
        # The adapter resolves the selected opaque value through this exact
        # allowlist. Discord values never become command arguments directly.
        "select_args": select_args,
    }
    return {
        "type": 3,
        "custom_id": custom_id,
        "placeholder": f"🎯 选择{phase_title(phase)}要刷的关卡",
        "min_values": 1,
        "max_values": 1,
        "options": options,
    }


# ---------------------------------------------------------------------------
# 材料驱动选关（PLAN_CLEARING 步骤 6）
# ---------------------------------------------------------------------------

# 一次计划卡进程内只解析一遍 stages.json（807KB / 616 关）。键取**资源目录**，
# 因为那才是决定内容的东西——用配置目录做键会让换了资源目录的调用拿到上一份。
_STAGE_DROPS_CACHE: dict[str, dict[str, dict[str, Any]]] = {}


def stage_drops(config: Config) -> dict[str, dict[str, Any]]:
    """`{关卡代号: {"materials": [主掉落材料名], "ap": 理智, "stage_id": 内部 id}}`。

    **这是「新活动自动跟随」的地基**：活动关的材料映射不再靠手工表——上游每次热更新
    带来新活动，`stages.json` 里就有它每一关的 `dropInfos`，下一张计划卡自动认识。

    只取 `NORMAL_DROP`（主掉落）。`EXTRA_DROP` 是副掉落（`1-7` 有 8 个），把它们算进来
    会让「刷这关补这个材料」失真——按副掉落去定关，期望产出可能差一个数量级。
    `FURNITURE` / `SPECIAL_DROP` 同理排除。

    资源本（`CE-6` / `AP-5` 这些）在 `stages.json` 里**只有 `FURNITURE`**，龙门币和红票
    不是以掉落建模的，所以它们的 `materials` 是空表——它们继续由 `farming_stage_table`
    手工表覆盖，两张表是**合并**关系，派生表不能替换手工表。

    **没有主掉落的关也留在表里**（`materials: []`）：`maa_farming` 要靠这张表把
    「关卡代号 → 内部 stageId / apCost」对上一图流与企鹅的掉落矩阵，
    而资源本、EX 关这些恰恰是掉落表里查不到的那批。

    任何读取失败都返回空表，不抛异常：旁路数据不该带走整张计划卡（D-2 的教训）。
    """
    cache_key = str(config.get("maa_resource_dir") or "")
    if cache_key in _STAGE_DROPS_CACHE:
        return _STAGE_DROPS_CACHE[cache_key]
    table: dict[str, dict[str, Any]] = {}
    try:
        names: dict[str, str] = {}
        stages: Any = None
        for directory in maa_copilot._resource_dirs(config):
            if not names:
                index = load_json(directory / "item_index.json", {})
                if isinstance(index, dict):
                    for item_id, detail in index.items():
                        name = (
                            detail.get("name") if isinstance(detail, dict) else detail
                        )
                        if isinstance(name, str) and name:
                            names[str(item_id)] = name
            if stages is None:
                loaded = load_json(directory / "stages.json", None)
                if isinstance(loaded, list):
                    stages = loaded
        for entry in stages or []:
            if not isinstance(entry, dict):
                continue
            code = str(entry.get("code") or "").strip()
            if not code:
                continue
            materials: list[str] = []
            for drop in entry.get("dropInfos") or []:
                if not isinstance(drop, dict):
                    continue
                if drop.get("dropType") != "NORMAL_DROP":
                    continue
                name = names.get(str(drop.get("itemId")))
                if name and name not in materials:
                    materials.append(name)
            try:
                ap = int(entry.get("apCost") or 0)
            except (TypeError, ValueError):
                ap = 0
            table[code] = {
                "materials": materials,
                "ap": ap,
                "stage_id": str(entry.get("stageId") or ""),
            }
    except Exception:  # noqa: BLE001 — (c) 上游数据形状不定，解析失败按空表（卡片照发）
        table = {}
    _STAGE_DROPS_CACHE[cache_key] = table
    return table


def material_stage_candidates(config: Config) -> dict[str, list[str]]:
    """`{材料名: [候选关卡]}`，**有序**，越靠前越优先。

    返回候选**列表**而不是单个关卡，因为同一材料常常有多个关会掉，而其中大多数
    是**已经关闭的往期活动关**。全局定死一个关会选中 `异铁组 → DH-8` 这种早就打不了的
    关，然后在「今天可选」那一步被整条丢掉——材料明明有开放的关可刷，却从推荐里消失了。
    真正的选择必须放到 `farming_recommendations()` 里、在当天可选集合内做。

    排序（`stages.json` **没有掉率**，所以这是启发式，不是算出来的最优解）：

    1. `farming_stage_table` 手工指定的关——用户显式写下的，不该被自动派生盖掉，
       而且资源本只有它覆盖得到；
    2. 理智消耗低的在前（同材料多关时，低理智关通常是刷素材的那个）；
    3. 关卡名字典序兜底，保证**确定性**——排序不稳的话，同样的库存今天推 A 明天推 B，
       用户会以为是缺口变了。
    """
    manual = config.get("farming_stage_table")
    manual = manual if isinstance(manual, dict) else {}
    derived: dict[str, list[tuple[int, str]]] = {}
    for stage, detail in stage_drops(config).items():
        for material in detail["materials"]:
            derived.setdefault(material, []).append((detail["ap"], stage))

    candidates: dict[str, list[str]] = {}
    for material in set(derived) | {str(key) for key in manual}:
        ordered: list[str] = []
        pinned = str(manual.get(material) or "").strip()
        if pinned:
            ordered.append(pinned)
        for _ap, stage in sorted(derived.get(material, [])):
            if stage not in ordered:
                ordered.append(stage)
        candidates[material] = ordered
    return candidates


def farming_recommendations(
    config: Config,
    depot_state: dict[str, Any],
    available_stages: set[str] | None = None,
    at: datetime | None = None,
    data: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """三项加权分推荐表。**算法整个在 `maa_farming`**，这里只是渲染层的入口。

    四期步骤 3 之前这里是「可用天数 = 库存 / 日均消耗」单指标排序；现在换成
    稀缺（复刻窗口）/ 缺口（理智当量）/ 效率（件每理智）三项加权，数据来自
    一图流与企鹅物流。`available_stages` 传 `None` 时由 `maa_farming` 自己按 D5
    算候选集（活动期只有活动关）。
    """
    return maa_farming.farming_result(
        config,
        depot_state,
        available_stages=available_stages,
        at=at,
        data=data,
    )


def farming_note(result: dict[str, Any]) -> str:
    """计划卡上的一句话说明：前三名的三项分、降级原因、数据来源。"""
    return maa_farming.farming_note(result)


def auto_stage(result: dict[str, Any]) -> tuple[str, str]:
    """今天自动定的关 + 一句为什么；定不下来返回 `("", 原因)`。"""
    return maa_farming.auto_stage(result)


def load_depot_state() -> dict[str, Any]:
    """读库存快照；读不出来就当空的——计划卡不因旁路数据失败而消失（D-2）。"""
    try:
        import maa_depot

        state = load_json(maa_depot.DEPOT_PATH, {})
    except (ImportError, OSError, ValueError):
        return {}
    return state if isinstance(state, dict) else {}


def current_farming_result(
    plan: Plan, config: Config
) -> dict[str, Any]:
    """今天的材料推荐。

    候选集**不再**是下拉的可选集：D5 规定活动期间理智 all in 活动关，
    所以由 `maa_farming.candidate_stages()` 说了算（活动期只有活动关，
    否则 `1-7` + 当天开放资源本）。下拉仍然照旧全给——手动选资源本是允许的。
    """
    del plan
    return farming_recommendations(config, load_depot_state())


def build_components(
    plan: Plan,
    config: Config,
    phase: PlanPhase,
) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
    """恰好两行：一个关卡下拉 + 一个「跳过本场 / 恢复本场」按钮（D2）。

    抄作业选关搬到了聊天触发的独立卡（`maa_action.py copilot card`，D6）。
    """
    registry: dict[str, dict[str, Any]] = {}
    stage_select = _stage_select(plan, config, registry, phase)

    label, suffix, style, args = (
        ("▶️ 恢复本场", "unskip", 3, ["plan", "skip-today", "off", phase])
        if plan.get("skip")
        else (
            f"⏭️ 跳过本场（{phase_title(phase)}）",
            "skip",
            4,
            ["plan", "skip-today", "on", phase],
        )
    )
    custom_id = f"{BUTTON_PREFIX}{phase}:{suffix}"
    registry[custom_id] = {
        "kind": "exec",
        "script": "maa_action.py",
        "args": args,
    }
    rows: list[dict[str, Any]] = [
        {"type": 1, "components": [stage_select]},
        {"type": 1, "components": [_button(label, custom_id, style=style)]},
    ]
    return (rows, registry)


def apply_auto_stage(
    result: dict[str, Any], phase: PlanPhase, at: datetime | None = None, *, force: bool = False
) -> str:
    """把自动定的关写进当日 `plan.json` 的**这一场**。返回写入的关卡，没写返回空串。

    **绝不覆盖用户的手动选择**：只有这一场的覆盖里根本没有 `stage`、或者上一次
    写它的就是本函数（`stage_source == "auto"`）时才写。用户从下拉选过、
    或在聊天里说过「早场刷 X」之后，该场 `stage_source` 是 `discord`，
    当天这一场就不会再被自动改掉——另一场不受影响（D3）。

    每场卡各跑一次：卡片上写的关就是这一场真正会跑的关。
    次日 `plan.json` 按日期自然失效，重新自动算。

    连带写下这一场的 **`farming_drops`**（第一名材料的 `{itemId: 还差多少个}`，
    给 `daily.toml` 的 Fight `drops` 用）和 **`farming_fallback_stage`**（第二名的关，
    刷够上限之后接着刷它，理智不浪费）。用户手动选关时 `maa_action.set_stage()`
    会把这两个字段清掉——手动选的关不带 drops 上限。

    `force=True` 只给 GUI 的「自动选关」（`maa_action.plan_auto_stage()`）用：用户明确
    把这一场交回给自动定关，所以跳过上面的闸门、改回 `auto`，之后建卡时也能继续改它。
    """
    stage, _why = auto_stage(result)
    if not stage:
        return ""
    drops = maa_farming.drops_cap(result)
    fallback = maa_farming.fallback_stage(result)
    moment = at or now_beijing()
    # 判据是 `stage_source` 而不是 `source`：`source` 记的是「最后一次写这份覆盖的是谁」，
    # 点一次「跳过」也会把它写成 discord，拿它当闸门等于点跳过就冻住当天的自动定关。
    with state_lock():
        current = check_schema("plan.json", load_json(PLAN_PATH, {}), PLAN_SCHEMA_VERSION)
        if (
            not isinstance(current, dict)
            or current.get("date") != moment.date().isoformat()
            or not isinstance(current.get("sessions"), dict)
        ):
            current = {"date": moment.date().isoformat(), "sessions": {}}
        sessions = current["sessions"]
        session = sessions.get(phase)
        session = dict(session) if isinstance(session, dict) else {}
        if not force and "stage" in session and session.get("stage_source") != "auto":
            return ""
        session["stage"] = stage
        session["stage_source"] = "auto"
        session["farming_drops"] = drops
        session["farming_fallback_stage"] = fallback
        session["updated_at"] = moment.isoformat()
        sessions[phase] = session
        current["updated_at"] = moment.isoformat()
        current["schema_version"] = PLAN_SCHEMA_VERSION
        atomic_write_json(PLAN_PATH, current)
    return stage


def today_stage_source(phase: PlanPhase, at: datetime | None = None) -> str:
    """这一场今天的关是谁写的：`auto`（缺口算的）/ `discord`（你选的）/ 空。"""
    return str(plan_sessions(at).get(phase, {}).get("stage_source") or "")


def build_embed(
    plan: Plan,
    config: Config,
    phase: PlanPhase,
    update: dict[str, Any] | None = None,
    farming: dict[str, Any] | None = None,
    stage_source: str = "",
    at: datetime | None = None,
) -> dict[str, Any]:
    activity_stages = config.get("activity_stages", [])
    activity_note = "、".join(str(item) for item in activity_stages) or "未配置"
    # skip 只作用于**本场**；今天的另一场和手动开跑都不受影响（D2）。
    skip = "是（另一场与手动开跑不受影响）" if plan.get("skip") else "否"
    # 「刷什么」要能一眼看出这关是自动定的还是自己选的。归属只认
    # `stage_source`（`today_stage_source()` 按场次从 plan.json 读），不拿「今天算出来
    # 的关恰好等于计划里的关」当依据：手选的关和缺口算的关撞上时那会说成自动选的。
    stage_line = plan_stage_label(plan)
    if stage_source == "auto":
        stage_line = f"{stage_line}（按材料缺口自动选）"
    elif stage_source == "discord":
        stage_line = f"{stage_line}（你手动选的）"
    fields: list[dict[str, Any]] = [
        {"name": "刷什么", "value": stage_line, "inline": True},
    ]
    if farming is not None:
        auto, why = auto_stage(farming)
        lines = [f"{'✅ 本场自动定为 ' + auto if auto else '⏸️ 本场没有自动改关'}：{why}"]
        cap = maa_farming.drops_cap(farming)
        spare = maa_farming.fallback_stage(farming)
        if cap and auto:
            quantity = next(iter(cap.values()))
            lines.append(
                f"🎯 刷够 {quantity} 个就停"
                + (f"，剩下的理智去 {spare}" if spare else "")
            )
        note = farming_note(farming)
        if note:
            lines.append(note)
        fields.append(
            {
                "name": "为什么" + ("（降级）" if farming.get("degraded") else ""),
                "value": "\n".join(lines)[:1024],
                "inline": False,
            }
        )
    fields.append({"name": "本场跳过", "value": skip, "inline": True})
    fields.append(
        {"name": "当前活动关", "value": activity_note[:1024], "inline": False}
    )
    deadline = activity_deadline_text(config, at)
    if deadline:
        # 读不出来就整行不显示——这是旁路信息，不值得占一行说「未知」。
        fields.append({"name": "活动截止", "value": deadline, "inline": False})
    fields.append(
        {
            "name": "🧪 理智规则",
            "value": medicine_label(str(plan.get("medicine", "none"))),
            "inline": False,
        }
    )
    fields.append(
        {
            "name": "每日剿灭",
            "value": "每天一把，早场先打，没拿到合成玉晚场补；本周满 1800 合成玉后不再打",
            "inline": False,
        }
    )
    if update:
        fields.append(
            {
                "name": "上游更新",
                "value": str(update.get("summary") or format_update_summary(update))[:1024],
                "inline": False,
            }
        )
    return {
        "title": f"{CARD_TITLE_PREFIX} · {phase_title(phase)}",
        "description": "从下拉菜单选择本场要刷的关卡；今天的覆盖会在明天自动失效。",
        "color": 0x57F287,
        "fields": fields,
        "footer": {
            "text": "体力不足时停止 · 碎石永久关闭 · 计划变更不会打断已开始的场次"
        },
        "timestamp": (at or now_beijing()).isoformat(),
    }


# ---------------------------------------------------------------------------
# 抄作业卡（四期 1c）：聊天说「抄作业」→ 一览 + 一个下拉，选中即去搜作业
# ---------------------------------------------------------------------------

COPILOT_CARD_TITLE = "🤖 抄作业：现在能抄的关"


def _scheduled_stages() -> dict[str, str]:
    """当前这一轮已排程的 `关卡 → 预计开始时刻`（读不出来一律空表，绝不抛）。"""
    watch = load_json(WATCH_PATH, {})
    token = str(watch.get("batch_token") or "") if isinstance(watch, dict) else ""
    if not token:
        return {}
    search = load_json(maa_copilot.SEARCHES_DIR / f"{token}.json", None)
    if not isinstance(search, dict) or (
        search.get("status") not in maa_copilot.LIVE_ROUND_STATUSES
    ):
        return {}
    when = str(search.get("scheduled_at") or "")
    try:
        label = f"{datetime.fromisoformat(when):%H:%M}"
    except (TypeError, ValueError):
        label = "待发"
    return {
        str(entry.get("stage") or ""): label
        for entry in (search.get("entries") or [])
        if isinstance(entry, dict)
    }


def _cleared_text(
    stage: str, modes: Sequence[str], prefix: str, *, has_raid: bool | None = None
) -> str:
    """突袭功能关掉时，带突袭的活动关「已通」只覆盖普通难度——卡上必须写明白，
    否则看到 ✅ 会以为突袭也打过了（`copilot_raid_switch_task` 为空）。"""
    import maa_clearing

    raid_off = (
        "raid" not in modes
        and has_raid is not False
        and bool(prefix)
        and maa_clearing.stage_nav_prefix(stage) == prefix
    )
    return "✅ 已通（突袭功能未启用）" if raid_off else "✅ 已通"


def _pending_status(
    stage: str,
    stage_id: str,
    modes: Sequence[str],
    pending: list[str],
    ctx: dict[str, Any],
    *,
    has_raid: bool | None = None,
) -> tuple[str, str]:
    """已适配的关此刻的状态：已通 / 排程 / 今日上限 / 突袭待补 / 练度不够 / 锁着 / 待抄。"""
    failure = ctx["stage_state"].get(stage)
    gaps = list(failure.get("gaps") or []) if isinstance(failure, dict) else []
    capped = maa_copilot.daily_capped_modes(ctx["ledger"], stage, pending, ctx["config"], ctx["at"])
    if not pending:
        return "cleared", _cleared_text(stage, modes, ctx["prefix"], has_raid=has_raid)
    if stage in ctx["scheduled"]:
        return "scheduled", f"⏳ 排程 {ctx['scheduled'][stage]}"
    if capped:
        # 当日上限只挡**自动**排轮；这一关照旧留在下拉里，手动想重打就重打（D14）。
        return "daily_cap", f"🚫 今日已尝试 {max(used for _mode, used in capped)} 次"
    if pending == ["raid"]:
        return "raid_pending", "🔁 普通已通、突袭待补"
    if gaps:
        return "gap", f"🚫 练度不满足（缺：{'；'.join(gaps[:2])}）"
    if isinstance(failure, dict) and failure.get("last_error"):
        return "gap", f"🚫 {str(failure['last_error'])[:60]}"
    # 单向启发：只在**能证明**这关锁着时开口，沉默不代表已解锁，
    # 所以它只是显示，永远不当闸门用（不变量 #29 的精神）。
    locked = maa_copilot.zone_progress_warning(stage, stage_id, ctx["roster"])
    return ("locked", f"🔒 {locked[:80]}") if locked else ("todo", "🕐 待抄")


def stage_pending(stage: str, stage_id: str, ctx: dict[str, Any]) -> tuple[tuple[str, ...], list[str], bool | None]:
    """一关 `(要打的模式, 还差的模式, 有没有突袭)`：抄作业一览和手动匹配用同一把尺子。

    `ctx` 要 `index / layout / prefix / config / ledger / roster / skland_done`（后者是按活动缓存的空字典）。
    """
    import maa_clearing
    import maa_gamedata

    has_raid = maa_copilot.stage_has_raid(stage_id, ctx["index"], ctx["layout"])
    modes = maa_clearing.required_modes(stage, ctx["prefix"], ctx["config"], has_raid=has_raid)
    pending = maa_copilot.ledger_pending_modes(ctx["ledger"], ctx["roster"], stage, stage_id, modes)
    # 和 watcher 同一把尺子（`collect_targets()`）：森空岛区域进度能精确到
    # 「链上前 N 关」时，手打过的关普通难度算过了。森空岛不分突袭，突袭仍看记账。
    act_id = maa_gamedata.act_id_of(stage_id)
    skland_done = ctx["skland_done"]
    if act_id not in skland_done:
        skland_done[act_id] = maa_gamedata.skland_cleared(ctx["layout"], ctx["roster"], act_id)
    if stage_id in skland_done[act_id]:
        pending = [mode for mode in pending if mode != "normal"]
    return modes, pending, has_raid


def _stage_row(stage: str, ctx: dict[str, Any]) -> dict[str, Any]:
    """抄作业一览的一行（`copilot_card_stages()` 逐关调）。`ctx` 是那一次读好的本地状态。"""
    ledger = ctx["ledger"]
    resolved = maa_copilot.resolve_copilot_stage(stage, ctx["index"])
    supported, detail = ctx["nav_of"](stage)
    marked = False
    if not supported:
        # 上游没写导航定义的关不自动进、也不给下拉（D8 / 不变量 #37）。
        status, text = "no_nav", f"⛔ {detail or '上游无导航'}"
    elif resolved is None:
        # 有导航键但本地 Tile-Pos 索引里没有 → `copilot find` 那步会直接拒，
        # 与其发一个点了必失败的选项，不如在一览里说清楚。
        status, text = "not_indexed", "⛔ 不在本地关卡索引里"
    else:
        modes, pending, has_raid = stage_pending(stage, resolved[0], ctx)
        entry = (ledger.get("stages") or {}).get(stage)
        marked = isinstance(entry, dict) and any(entry.get(mode) for mode in ("normal", "raid"))
        status, text = _pending_status(stage, resolved[0], modes, pending, ctx, has_raid=has_raid)
    return {
        "stage": stage,
        "code": resolved[1] if resolved else "",
        "category": maa_copilot.stage_category(stage),
        "materials": (ctx["drops"].get(stage) or {}).get("materials") or [],
        "nav": status not in {"no_nav", "not_indexed"},
        "reason": text if status in {"no_nav", "not_indexed"} else "",
        "status": status,
        "status_text": text,
        # 本地记账里有通关记录（MAA 打赢的或手动标的）：GUI 据此给「撤销通关记录」。
        "ledger_cleared": marked,
    }


def _stage_row_context(config: Config, at: datetime | None) -> dict[str, Any]:
    """`_stage_row()` 要的本地状态，一次读齐。"""
    import maa_gamedata

    index = maa_copilot.load_stage_index(config)
    watch = load_json(WATCH_PATH, {})
    activity_key = current_activity_key(config, at)
    prefix = maa_copilot._activity_prefix(activity_key)
    # 监控停着时它存的还是上一期活动：那份逐关失败记录不能套到这一期上。
    stage_state = (
        watch.get("stage_state")
        if isinstance(watch, dict) and watch.get("activity_key") == activity_key
        else {}
    )
    return {
        "config": config,
        "at": at,
        "index": index,
        "prefix": prefix,
        "nav_of": maa_copilot.copilot_nav_checker(config, prefix, index),
        "drops": stage_drops(config),
        "stage_state": stage_state if isinstance(stage_state, dict) else {},
        "ledger": ledger if isinstance(ledger := maa_copilot.load_ledger(), dict) else {},
        "roster": maa_copilot.load_roster(),
        "scheduled": _scheduled_stages(),
        "layout": maa_gamedata.load_layout(),
        "skland_done": {},
    }


def copilot_card_stages(
    config: Config, at: datetime | None = None
) -> tuple[list[dict[str, Any]], bool]:
    """`([{stage, code, materials, nav, reason, status, status_text}], 是不是活动期)`。

    候选集就是自动路径的目标集合（四期 2b）：**当期活动前缀在本地关卡索引里的
    全部关**（不只是 `maa activity` 推荐的那 4 关），外加已通关的关——手动路径
    允许重打（D14）。没有活动时退化成**当天开放的资源本 + `1-7`**。

    活动期只列**上游已适配**（有导航、在本地索引里）的关（2026-12-02 用户定）：
    新活动刚上线、MAA 还没适配时列表是空的，页面只显示活动名和截止时间；
    还差几关见 `activity_adaptation()`。

    **只读本地**：关卡索引、上游 `tasks/Stages/*.json` 的导航键、`stages.json`
    的主掉落、`copilot/ledger.json`、`copilot/roster.json`、游戏数据缓存、
    MaaCore 活动缓存、`activity_watch.json`。
    零网络、零子进程，整条按钮路径必须 < 20s（不变量 #6）。
    """
    ctx = _stage_row_context(config, at)
    prefix = ctx["prefix"]
    if prefix:
        rows = [_stage_row(stage, ctx) for stage in maa_copilot.activity_stage_codes(ctx["index"], prefix)]
        return [row for row in rows if row["nav"]], True
    candidates = [stage for _label, stage, _desc in current_supply_choices(config, at)] + ["1-7"]
    return [_stage_row(stage, ctx) for stage in candidates], False


def activity_adaptation(
    config: Config, at: datetime | None = None, *, index: dict[str, Any] | None = None
) -> dict[str, Any] | None:
    """游戏数据里当期活动的战斗关，按「上游适配了没有」分两份；没有当期活动 → `None`。

    适配 = 能导航过去（`copilot_nav_checker()`）且在本地 Tile-Pos 索引里，和
    `copilot_card_stages()` 列进一览的条件相同。只读本地。
    """
    entry = gamedata_activity(at)
    if entry is None:
        return None
    index = index if index is not None else maa_copilot.load_stage_index(config)
    nav_of = maa_copilot.copilot_nav_checker(config, entry["family"], index)
    codes = maa_copilot.activity_stage_codes({"codes": entry["codes"]}, entry["family"])
    supported = [
        code for code in codes
        if nav_of(code)[0] and maa_copilot.resolve_copilot_stage(code, index) is not None
    ]
    return {
        **entry,
        "codes": codes,
        "supported": supported,
        "unadapted": [code for code in codes if code not in supported],
    }


def copilot_card_footer(config: Config) -> str:
    times = " / ".join(
        session_time(config, phase)
        for phase in PLAN_PHASES
        if session_schedule(config)[phase]["enabled"]
    )
    minutes = max(0, int(config.get("copilot_blackout_minutes", 25)))
    if not times or minutes == 0:
        return "抄作业与日常互斥"
    return f"抄作业与日常互斥 · {times} 前 {minutes} 分钟不接受"


def copilot_card_view(
    config: Config, at: datetime | None = None
) -> tuple[dict[str, Any], list[tuple[str, str, str]]]:
    """抄作业卡的 `(embed, [(标签, 关卡, 说明)])`。选项已按导航键过滤。"""
    rows, in_activity = copilot_card_stages(config, at)
    lines: list[str] = []
    options: list[tuple[str, str, str]] = []
    for row in rows:
        materials = "、".join(row["materials"])
        lines.append(
            f"`{row['stage']}`"
            + (f" · {materials}" if materials else "")
            + f" · {row['status_text']}"
        )
        if row["nav"]:
            label = f"{row['stage']} · {materials}" if materials else row["stage"]
            options.append((label, row["stage"], row["status_text"]))
    fields: list[dict[str, Any]] = [
        {
            "name": "当前活动关" if in_activity else "资源本 / 主线（当前无活动）",
            "value": ("\n".join(lines) or "没有可抄的关")[:1024],
            "inline": False,
        }
    ]
    deadline = activity_deadline_text(config, at)
    if deadline:
        fields.append({"name": "活动截止", "value": deadline, "inline": False})
    embed = {
        "title": COPILOT_CARD_TITLE,
        "description": (
            "自动路径会把上游有导航定义的关按理智排队抄完（普通 + 突袭），这里是它的进度。\n"
            "从下拉里选一关＝**立刻**去 prts.plus 搜作业，搜到就直接开跑；"
            "已通的关也能选，那是重打。上游没写导航定义的关不在下拉里，MAA 进不去。"
        ),
        "color": 0x5865F2,
        "fields": fields,
        "footer": {"text": copilot_card_footer(config)},
        "timestamp": (at or now_beijing()).isoformat(),
    }
    return embed, options[:25]


def retire_old_plan_cards(token: str, channel_id: str) -> dict[str, int]:
    """Remove controls from recent superseded plan cards.

    标题现在带场次后缀（`… · 早场 08:00`），所以按**前缀**匹配——
    21:50 的晚场卡要能收掉早上那张。
    """
    result = {"retired": 0, "failed": 0}
    messages = discord_request(
        token,
        "GET",
        f"/channels/{channel_id}/messages?limit=100",
    )
    if not isinstance(messages, list):
        return result
    for message in messages:
        if not isinstance(message, dict) or not message.get("components"):
            continue
        embeds = message.get("embeds", [])
        if not isinstance(embeds, list) or not any(
            isinstance(embed, dict)
            and str(embed.get("title") or "").startswith(CARD_TITLE_PREFIX)
            for embed in embeds
        ):
            continue
        message_id = str(message.get("id", ""))
        if not message_id.isdigit():
            continue
        try:
            discord_request(
                token,
                "PATCH",
                f"/channels/{channel_id}/messages/{message_id}",
                {"components": []},
            )
            result["retired"] += 1
        except Exception:  # noqa: BLE001 — (c) 收旧卡按钮尽力而为，只计失败数
            result["failed"] += 1
    return result


def main(argv: list[str] | None = None) -> int:
    phase = select_phase(list(argv or []))
    config = load_config()
    token, channel_id = _discord_outlet(config)
    has_discord = bool(token and channel_id)
    # D1：只有早场卡跟随上游更新。晚场卡跑 brew / `maa update` 既没有意义
    # （早上刚跟过），又会在 21:50 引入一次几分钟的网络等待。
    update = check_and_update_upstream(token, channel_id, config) if phase == "am" else None
    # Availability changes daily at the game reset and independently of the
    # MaaCore package update, so probe it for every plan card.
    activity_ok, activity_detail = refresh_activity_stages(config)
    if not activity_ok:
        maa_notify.notify(
            "❌ 活动关探测失败",
            activity_detail[:500],
            level="timeSensitive",
            notification_id="activity-probe",
            url="wadosmaa://today",
        )
        if has_discord:
            try:
                discord_request(
                    token,
                    "POST",
                    f"/channels/{channel_id}/messages",
                    {
                        "embeds": [
                            {
                                "title": "❌ MAA 活动关探测失败",
                                "description": activity_detail[:1500],
                                "color": 0xED4245,
                                "timestamp": now_beijing().isoformat(),
                            }
                        ],
                        "allowed_mentions": {"parse": []},
                    },
                )
            except Exception as exc:  # noqa: BLE001 — (c) 通知发送失败不覆盖探测错误
                print(f"活动关探测失败 Discord 告警发送失败：{type(exc).__name__}: {exc}", file=sys.stderr)
        raise RuntimeError(activity_detail)
    # A successful refresh rewrites config.json and mutates this copy; reload
    # so the card is always derived from the just-persisted source of truth.
    config = load_config()
    # 材料缺口 → 自动定关，必须发生在读 plan 和建卡片**之前**：卡片上写的关
    # 就是**本场**真正会跑的关。用户手动选过的那一场当天不动（见 apply_auto_stage）。
    farming = current_farming_result(effective_plan(phase=phase), config)
    apply_auto_stage(farming, phase)
    plan = effective_plan(phase=phase)
    cleanup_run_files(int(config.get("retention_days", 14)))

    if has_discord:
        components, entries = build_components(plan, config, phase)
        # Registry writes are a merge under the shared lock.
        with state_lock():
            registry = load_json(BUTTONS_PATH, {})
            if not isinstance(registry, dict):
                raise RuntimeError("共享按钮登记表格式错误")
            # Invalidates removed controls on old cards, including run-now and all
            # medication buttons, while preserving other features' registry keys.
            for custom_id in list(registry):
                if custom_id.startswith(BUTTON_PREFIX):
                    registry.pop(custom_id)
            # Expire stale copilot candidate buttons (kept under their own
            # hermes:btn:maa-copilot: prefix, untouched by the sweep above).
            # Mutates this same registry so the write below can't resurrect them.
            maa_copilot.prune_expired_searches(registry)
            registry.update(entries)
            atomic_write_json(BUTTONS_PATH, registry)

        cleanup_result = cleanup_old_threads(token)
        retired = retire_old_plan_cards(token, channel_id)
        embed = build_embed(
            plan, config, phase, update, farming, today_stage_source(phase)
        )
        if cleanup_result["failed"]:
            embed["footer"]["text"] += f" · {cleanup_result['failed']} 个旧子区删除失败"
        if retired["failed"]:
            embed["footer"]["text"] += f" · {retired['failed']} 张旧卡片收起失败"
        posted = discord_request(
            token,
            "POST",
            f"/channels/{channel_id}/messages",
            {
                "embeds": [embed],
                "components": components,
                "allowed_mentions": {"parse": []},
            },
        )
        record_card(phase, posted, update)
    else:
        with state_lock():
            maa_copilot.prune_expired_searches(None)

    # 不变量 #56：森空岛每日体检必须无条件执行，不受 Discord 是否配置影响。
    _skland_health_notice(token, channel_id)
    _client_version_notice(config)
    if update is not None and not update.get("ok"):
        raise RuntimeError("maa 上游更新失败；已发送红色告警")
    return 0


# 最新一张计划卡（K3：GUI 改了计划，Discord 上那张卡跟着 PATCH）。只记**最新**一张：
# 21:50 的晚场卡发出时早场卡已被 `retire_old_plan_cards()` 收起，再 PATCH 它会把收起的
# 控件放回去。
CARD_STATE_PATH = STATE_DIR / "plan_card.json"


def record_card(phase: PlanPhase, posted: Any, update: dict[str, Any] | None) -> None:
    message_id = str(posted.get("id", "")) if isinstance(posted, dict) else ""
    if not message_id.isdigit():
        return
    summary = ""
    if update:
        summary = str(update.get("summary") or format_update_summary(update))[:1024]
    atomic_write_json(CARD_STATE_PATH, {
        "phase": phase,
        "message_id": message_id,
        "date": now_beijing().date().isoformat(),
        "update_summary": summary,
    })


def refresh_card(phase: PlanPhase, at: datetime | None = None) -> str:
    """按现在的计划重画**今天最新那张**这一场的计划卡（embed + 控件），PATCH 回去。

    不是这一场 / 不是今天 / 没记录 → 什么都不做，返回原因。只重画，不重新自动定关、
    不跟上游、不发新卡。由 `maa_action plan refresh-card` 在脱离会话的子进程里调。
    """
    now = at or now_beijing()
    state = load_json(CARD_STATE_PATH, {})
    if not isinstance(state, dict) or state.get("phase") != phase:
        return "Discord 上最新的计划卡不是这一场，不用刷新"
    if state.get("date") != now.date().isoformat():
        return "这一场今天的计划卡还没发，不用刷新"
    message_id = str(state.get("message_id") or "")
    if not message_id.isdigit():
        return "没记下计划卡的消息 id"
    config = load_config()
    token, channel_id = _discord_outlet(config)
    if not token or not channel_id:
        return "未配置 Discord，无需刷新计划卡"
    plan = effective_plan(phase=phase)
    components, entries = build_components(plan, config, phase)
    with state_lock():
        registry = load_json(BUTTONS_PATH, {})
        if not isinstance(registry, dict):
            raise RuntimeError("共享按钮登记表格式错误")
        # 只换这一场的键：跳过 / 恢复按钮的 custom_id 不同，旧的那个要删掉。
        for custom_id in list(registry):
            if custom_id.startswith(f"{BUTTON_PREFIX}{phase}:"):
                registry.pop(custom_id)
        registry.update(entries)
        atomic_write_json(BUTTONS_PATH, registry)
    try:
        farming: dict[str, Any] | None = current_farming_result(plan, config)
    except Exception as exc:  # noqa: BLE001 — (c) 材料推荐只是卡上的一段说明，拿不到也要把计划刷新上去
        print(f"刷新计划卡时材料推荐失败：{type(exc).__name__}: {exc}", file=sys.stderr)
        farming = None
    update = {"ok": True, "summary": state["update_summary"]} if state.get("update_summary") else None
    embed = build_embed(plan, config, phase, update, farming, today_stage_source(phase), now)
    embed["footer"]["text"] += f" · {now:%H:%M} 已按 Wado's MAA 的修改刷新"
    discord_request(
        token,
        "PATCH",
        f"/channels/{channel_id}/messages/{message_id}",
        {"embeds": [embed], "components": components, "allowed_mentions": {"parse": []}},
    )
    return f"已刷新 Discord 上的{phase_title(phase)}计划卡"


def _client_version_notice(config: Config) -> None:
    """查一次 App Store：本机的游戏客户端落后就提醒去更新（2026-12-02 早场就是没更新客户端）。

    只提醒、不挡开打：商店可能先于服务器放出新版，旧客户端还能登录。挡开打的只有游戏
    真弹出「已过时」（日常记的那一笔），那时日常自己会发加急通知，这里就不重复。
    查不到、出错都不能拖垮计划卡。
    """
    import maa_upstream

    try:
        result = maa_upstream.check_client_version(config)
        if not result["behind"] or maa_upstream.client_outdated_reason(config):
            return
        maa_notify.notify(
            "📲 游戏客户端有新版本",
            f"App Store 上是 {result['store']}，本机是 {result['installed']}。"
            "去 PlayCover 装新版本；在那之前照常开打，游戏真弹出「已过时」才会停。",
            level="active",
            notification_id="client-version",
            url="wadosmaa://today",
        )
    except Exception as exc:  # noqa: BLE001 — (c) 版本提醒不许拖垮计划卡
        print(f"客户端版本检查失败：{type(exc).__name__}: {exc}", file=sys.stderr)


def _skland_health_notice(token: str, channel_id: str) -> None:
    """森空岛每日体检：过期 / 读不到就发一条，一天一条（`daily_health_check()`）。

    挂在计划卡后面而不是活动监控里：监控可能被暂停，计划卡每天必跑。
    体检本身的失败不能拖垮计划卡。
    """

    def notify(title: str, body: str) -> None:
        maa_notify.notify(
            title[:256],
            body[:600],
            level="timeSensitive",
            notification_id="skland-health",
            url="wadosmaa://settings",
        )
        if token and channel_id:
            discord_request(
                token,
                "POST",
                f"/channels/{channel_id}/messages",
                {
                    "embeds": [
                        {
                            "title": title[:256],
                            "description": body[:1500],
                            "color": 0xED4245,
                            "timestamp": now_beijing().isoformat(),
                        }
                    ],
                    "allowed_mentions": {"parse": []},
                },
            )

    try:
        import maa_skland

        maa_skland.daily_health_check(notify)
    except Exception as exc:  # noqa: BLE001 — (c) 体检不许拖垮计划卡
        print(f"森空岛体检失败：{type(exc).__name__}: {exc}", file=sys.stderr)


if __name__ == "__main__":
    try:
        raise SystemExit(main(sys.argv[1:]))
    except Exception as exc:  # noqa: BLE001 — (a) 进程顶层：打一行再以 1 退出
        print(f"MAA 计划卡失败：{type(exc).__name__}: {exc}", file=sys.stderr)
        raise SystemExit(1)
