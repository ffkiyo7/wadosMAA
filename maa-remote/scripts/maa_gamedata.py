#!/usr/bin/env python3
"""活动关卡的「地形」：哪些关在哪个区域、谁解锁谁、区域叫什么（2026-10-19）。

来源是 ArknightsGameData 简中服的 `stage_table.json` 与 `zone_table.json`。
上游 MaaResource 里没有这两样：`stages.json` 不带 EX 的理智、Tile-Pos 不带区域，
而抄作业「从头抄到尾」要知道三件事——

1. 剧情关（`isStoryOnly`）和教学关（`-TR-`）挡在哪一关前面（`unlockCondition`）；
2. EX / S 关在哪个区域、那个区域的入口按钮上写什么（`zoneNameSecond`）；
3. EX 关一次要多少理智（`apCost`，上游 `stages.json` 里没有）。

原表 20 MB，只抽活动关（`act*`）存成一份小缓存 `copilot/gamedata.json`。
**排轮与执行都只读缓存**（`load_layout()`），抓取由 `refresh_layout()` 单独做，
抓不到就沿用旧缓存——这份数据只在新活动上线时才会变。

2026-12-02 起还抽 `activity_table.json` 的活动起止（`basicInfo`）和区域 → 活动
（`zoneToActivity`）：MAA 上游的活动列表（`StageActivityV2.json`）是人工维护的，新活动
上线后要等几小时到一天才收录；游戏数据随客户端更新就有，活动一开就能认出来、
拿到截止时间（`open_activities()`）。抓取改成按仓库提交号：一小时最多问一次
`git ls-remote`，提交号变了才按那个提交重抓；问不到时退回一天一次。
"""

from __future__ import annotations

import json
import re
import subprocess
import urllib.request
from collections import Counter
from datetime import datetime, timedelta
from typing import Any

from maa_common import BEIJING, STATE_DIR, Config, atomic_write_json, load_json, now_beijing

GAMEDATA_PATH = STATE_DIR / "copilot" / "gamedata.json"
DEFAULT_GAMEDATA_BASE = (
    "https://raw.githubusercontent.com/Kengxxiao/ArknightsGameData/master/zh_CN/gamedata/excel"
)
# 按提交号抓同一份数据（三张表必须来自同一个提交）。
GAMEDATA_REPO = "https://github.com/Kengxxiao/ArknightsGameData.git"
GAMEDATA_COMMIT_BASE = (
    "https://raw.githubusercontent.com/Kengxxiao/ArknightsGameData/{sha}/zh_CN/gamedata/excel"
)
GAMEDATA_TTL = timedelta(hours=24)
# 问仓库提交号的间隔：新活动随客户端更新进游戏数据，一小时内就能认出来。
GAMEDATA_CHECK_INTERVAL = timedelta(hours=1)
GAMEDATA_REMOTE_TIMEOUT = 20
GAMEDATA_MAX_BYTES = 64 * 1024 * 1024
GAMEDATA_SCHEMA = 1

# 突袭变体与普通关共用代号，只多一个 `#f#` 后缀；排轮里突袭另有 `#raid` 条目，
# 这里只保留普通关。
RAID_VARIANT_MARK = "#f#"
ACT_STAGE_RE = re.compile(r"^(act[A-Za-z0-9]+?)_")


def act_id_of(stage_id: str) -> str:
    """`act52side_04` → `act52side`；不是活动关返回空串。"""
    match = ACT_STAGE_RE.match(str(stage_id or ""))
    return match.group(1) if match else ""


def _fetch(url: str, timeout: int) -> Any:
    request = urllib.request.Request(url, headers={"User-Agent": "maa-remote"})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        raw = response.read(GAMEDATA_MAX_BYTES + 1)
    if len(raw) > GAMEDATA_MAX_BYTES:
        raise RuntimeError(f"{url} 超过大小上限")
    return json.loads(raw.decode("utf-8"))


def _raid_base_ids(raw_stages: Any) -> set[str]:
    """`stage_table.stages` 里带 `#f#` 突袭变体的基础 `stageId` 集合。"""
    if not isinstance(raw_stages, dict):
        return set()
    return {
        str(stage_id).split(RAID_VARIANT_MARK, 1)[0]
        for stage_id, info in raw_stages.items()
        if isinstance(info, dict) and RAID_VARIANT_MARK in str(stage_id)
    }


def _extract_stages(raw_stages: Any) -> dict[str, Any]:
    stages: dict[str, Any] = {}
    if not isinstance(raw_stages, dict):
        return stages
    raid_ids = _raid_base_ids(raw_stages)
    for stage_id, info in raw_stages.items():
        sid = str(stage_id)
        if not isinstance(info, dict) or RAID_VARIANT_MARK in sid or not act_id_of(sid):
            continue
        unlock = [
            str(cond.get("stageId") or "")
            for cond in info.get("unlockCondition") or []
            if isinstance(cond, dict) and cond.get("stageId")
        ]
        try:
            ap_cost = int(info.get("apCost") or 0)
        except (TypeError, ValueError):
            ap_cost = 0
        stages[sid] = {
            "code": str(info.get("code") or ""),
            "zone_id": str(info.get("zoneId") or ""),
            "story": bool(info.get("isStoryOnly")),
            "ap_cost": ap_cost,
            "unlock": unlock,
            "has_raid": sid in raid_ids,
        }
    return stages


def _extract_zones(raw_zones: Any) -> dict[str, Any]:
    zones: dict[str, Any] = {}
    if not isinstance(raw_zones, dict):
        return zones
    for zone_id, info in raw_zones.items():
        if not isinstance(info, dict) or not act_id_of(zone_id):
            continue
        zones[str(zone_id)] = {
            "name": str(info.get("zoneNameSecond") or info.get("zoneNameFirst") or ""),
            "index": int(info.get("zoneIndex") or 0),
        }
    return zones


def extract_layout(stage_table: Any, zone_table: Any) -> dict[str, Any]:
    """原表 → 只含活动关的瘦身版 `{"stages": {...}, "zones": {...}}`。"""
    raw_stages = stage_table.get("stages") if isinstance(stage_table, dict) else None
    raw_zones = zone_table.get("zones") if isinstance(zone_table, dict) else None
    return {"stages": _extract_stages(raw_stages), "zones": _extract_zones(raw_zones)}


def extract_activities(activity_table: Any) -> dict[str, Any]:
    """`activity_table.json` → 带关卡的活动起止 + 区域 → 活动（只留带关卡的活动）。

    时刻是 Unix 秒（游戏数据原样），换北京时间交给 `open_activities()`。
    """
    activities: dict[str, Any] = {}
    basic = activity_table.get("basicInfo") if isinstance(activity_table, dict) else None
    for act_id, info in (basic or {}).items():
        if not isinstance(info, dict) or not info.get("hasStage"):
            continue
        try:
            times = {key: int(info[field]) for key, field in (
                ("start", "startTime"), ("end", "endTime"), ("reward_end", "rewardEndTime"),
            )}
        except (KeyError, TypeError, ValueError):
            continue
        activities[str(act_id)] = {
            "name": str(info.get("name") or "")[:60],
            "replicate": bool(info.get("isReplicate")),
            **times,
        }
    raw_zones = activity_table.get("zoneToActivity") if isinstance(activity_table, dict) else None
    zone_activity = {
        str(zone): str(act)
        for zone, act in (raw_zones or {}).items()
        if str(act) in activities
    }
    return {"activities": activities, "zone_activity": zone_activity}


def _dict_field(data: dict[str, Any], key: str) -> dict[str, Any]:
    value = data.get(key)
    return value if isinstance(value, dict) else {}


def load_layout() -> dict[str, Any]:
    """读缓存，**不发请求**。没有缓存返回空的 layout。"""
    data = load_json(GAMEDATA_PATH, {})
    if not isinstance(data, dict) or data.get("schema") != GAMEDATA_SCHEMA:
        return {"stages": {}, "zones": {}, "activities": {}, "zone_activity": {}}
    return {
        "stages": _dict_field(data, "stages"),
        "zones": _dict_field(data, "zones"),
        "activities": _dict_field(data, "activities"),
        "zone_activity": _dict_field(data, "zone_activity"),
        "fetched_at": str(data.get("fetched_at") or ""),
        "checked_at": str(data.get("checked_at") or ""),
        "sha": str(data.get("sha") or ""),
    }


def layout_age(
    layout: dict[str, Any], at: datetime | None = None, *, field: str = "fetched_at"
) -> timedelta | None:
    try:
        fetched = datetime.fromisoformat(str(layout.get(field) or ""))
    except ValueError:
        return None
    if fetched.tzinfo is None:
        return None
    age = (at or now_beijing()) - fetched
    return age if age >= timedelta(0) else None


def _remote_head(timeout: int = GAMEDATA_REMOTE_TIMEOUT) -> str:
    """ArknightsGameData 默认分支的提交号；问不到返回空串（不抛）。"""
    try:
        result = subprocess.run(
            ["git", "ls-remote", GAMEDATA_REPO, "HEAD"],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    sha = (result.stdout.split() or [""])[0] if result.returncode == 0 else ""
    return sha if re.fullmatch(r"[0-9a-f]{40}", sha) else ""


def _write_cache(layout: dict[str, Any]) -> None:
    keys = ("stages", "zones", "activities", "zone_activity", "fetched_at", "checked_at", "sha")
    atomic_write_json(
        GAMEDATA_PATH, {"schema": GAMEDATA_SCHEMA, **{key: layout.get(key) for key in keys}}
    )


def _complete(layout: dict[str, Any]) -> bool:
    return bool(layout["stages"]) and bool(layout["activities"])


def _cache_fresh(layout: dict[str, Any], at: datetime) -> bool:
    age = layout_age(layout, at)
    return _complete(layout) and age is not None and age < GAMEDATA_TTL


def _checked_recently(layout: dict[str, Any], at: datetime) -> bool:
    checked = layout_age(layout, at, field="checked_at")
    return checked is not None and checked < GAMEDATA_CHECK_INTERVAL


def _fetch_base(config: Config, layout: dict[str, Any], force: bool, at: datetime) -> str | None:
    """这一次要不要抓、从哪抓：返回 raw 地址前缀；不用抓返回 `None`。

    自定义了 `gamedata_base_url` 就按老规矩一天一次；默认源一小时问一次提交号，
    变了才抓那个提交，问不到时也退回一天一次。
    """
    custom = str(config.get("gamedata_base_url") or "").strip().rstrip("/")
    if custom:
        return custom if force or not _cache_fresh(layout, at) else None
    if not force and _complete(layout) and _checked_recently(layout, at):
        return None
    sha = _remote_head()
    unchanged = bool(sha) and sha == layout.get("sha")
    if not force and _complete(layout) and (unchanged or (not sha and _cache_fresh(layout, at))):
        # 提交号没变（或问不到但缓存还新）：记下问的时刻，一小时内不再问。
        _write_cache({**layout, "checked_at": at.isoformat()})
        return None
    layout["sha"] = sha
    return GAMEDATA_COMMIT_BASE.format(sha=sha) if sha else DEFAULT_GAMEDATA_BASE


def refresh_layout(
    config: Config, *, force: bool = False, timeout: int = 60
) -> tuple[dict[str, Any], str]:
    """该抓（见 `_fetch_base()`，或 `force`）就重抓一次，返回 `(layout, 抓取失败的说明)`。

    抓不到不抛：旧缓存照用，说明交给调用方决定要不要提示。
    """
    layout = load_layout()
    at = now_beijing()
    sha_before = layout.get("sha")
    base = _fetch_base(config, layout, force, at)
    if base is None:
        return layout, ""
    try:
        stage_table = _fetch(f"{base}/stage_table.json", timeout)
        zone_table = _fetch(f"{base}/zone_table.json", timeout)
        activity_table = _fetch(f"{base}/activity_table.json", timeout)
        fresh = {**extract_layout(stage_table, zone_table), **extract_activities(activity_table)}
    except Exception as exc:  # noqa: BLE001 — (c) 网络 / 格式问题一律退回旧缓存
        layout["sha"] = sha_before
        return layout, f"游戏数据抓取失败：{type(exc).__name__}: {exc}"[:300]
    if not fresh["stages"]:
        layout["sha"] = sha_before
        return layout, "游戏数据里一个活动关都没有，格式可能变了"
    fresh.update(fetched_at=at.isoformat(), checked_at=at.isoformat(), sha=layout.get("sha") or "")
    _write_cache(fresh)
    return fresh, ""


# ---------------------------------------------------------------------------
# 查询
# ---------------------------------------------------------------------------

# 活动的普通关（`DS-1`）：认活动的关卡前缀只看它们。
NUMBERED_CODE_RE = re.compile(r"^([A-Z]{1,8})-\d{1,2}$")


def activity_stage_map(layout: dict[str, Any], act_id: str) -> dict[str, str]:
    """这个活动的全部**战斗关**：`{关卡代号: stageId}`（剧情关、教学关不算）。

    按区域 → 活动（`zoneToActivity`）归属：复刻活动的关挂在 `act46sre_zone*` 下，
    关卡 id 却可能还是原活动的。
    """
    zones = {zone for zone, act in (layout.get("zone_activity") or {}).items() if act == act_id}
    result: dict[str, str] = {}
    for stage_id, info in (layout.get("stages") or {}).items():
        if not isinstance(info, dict) or info.get("zone_id") not in zones:
            continue
        code = str(info.get("code") or "")
        if code and stage_kind(info) == "battle":
            result.setdefault(code, str(stage_id))
    return result


def _beijing(seconds: Any) -> datetime | None:
    try:
        return datetime.fromtimestamp(int(seconds), BEIJING)
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def activity_entry(layout: dict[str, Any], act_id: str) -> dict[str, Any] | None:
    """一个带关卡的活动：名字、起止（北京时间）、关卡前缀、和 MAA 同格式的 key。

    key 照 MAA 活动列表的写法拼（`SideStory「星星不愿入睡」|DS`，复刻加「复刻」），
    和 `maa_plan_card.activity_target()` 认的是同一期时 key 相同，账本不会因为换来源被归档。
    没有普通关（认不出前缀）的活动返回 `None`。
    """
    info = (layout.get("activities") or {}).get(act_id)
    if not isinstance(info, dict):
        return None
    start, end, reward_end = (_beijing(info.get(key)) for key in ("start", "end", "reward_end"))
    codes = activity_stage_map(layout, act_id)
    families = Counter(
        match.group(1) for code in codes if (match := NUMBERED_CODE_RE.match(code))
    )
    if start is None or end is None or not families:
        return None
    name = str(info.get("name") or act_id)
    title = f"SideStory「{name}」" + ("复刻" if info.get("replicate") else "")
    family = families.most_common(1)[0][0]
    return {
        "id": act_id,
        "name": name,
        "title": title,
        "family": family,
        "key": f"{title}|{family}",
        "start": start,
        "end": end,
        "reward_end": reward_end or end,
        "codes": codes,
    }


def open_activities(
    layout: dict[str, Any], at: datetime | None = None, *, until: str = "end"
) -> list[dict[str, Any]]:
    """游戏数据里**此刻开放**、带普通关的活动，开始最晚的在前（见 `activity_entry()`）。

    `until="reward_end"`：关卡关了、商店还能兑换的也算（截止提醒用）。
    """
    moment = at or now_beijing()
    found = [
        entry
        for act_id in (layout.get("activities") or {})
        if (entry := activity_entry(layout, str(act_id))) is not None
        and entry["start"] <= moment < entry[until]
    ]
    found.sort(key=lambda entry: entry["start"], reverse=True)
    return found


def stage_info(layout: dict[str, Any], stage_id: str) -> dict[str, Any] | None:
    info = (layout.get("stages") or {}).get(str(stage_id or ""))
    return info if isinstance(info, dict) else None


def stage_has_raid(layout: dict[str, Any], stage_id: str) -> bool | None:
    """这关在游戏数据里有没有突袭变体（`#f#`）；旧缓存无此字段或查不到返回 `None`。"""
    info = stage_info(layout, stage_id)
    if info is None or not isinstance(info.get("has_raid"), bool):
        return None
    return info["has_raid"]


def zone_name(layout: dict[str, Any], zone_id: str) -> str:
    info = (layout.get("zones") or {}).get(str(zone_id or ""))
    return str(info.get("name") or "") if isinstance(info, dict) else ""


def stage_kind(info: dict[str, Any]) -> str:
    """`story`（纯剧情）/ `tutorial`（教学关，固定阵容）/ `battle`。"""
    if info.get("story"):
        return "story"
    if "-TR-" in str(info.get("code") or ""):
        return "tutorial"
    return "battle"


def ap_cost(layout: dict[str, Any], stage_id: str) -> int | None:
    info = stage_info(layout, stage_id)
    if info is None:
        return None
    cost = int(info.get("ap_cost") or 0)
    return cost if cost > 0 else None


def ancestors(layout: dict[str, Any], stage_id: str) -> list[str]:
    """同一活动里 `stage_id` 的全部前置关（不含自己），**由远到近**排好。

    只沿 `unlockCondition` 走、只走同一活动的关：`YW-ST-1` 的前置 `main_01-10`
    是主线关，不归这里管。环（数据坏了）靠 `seen` 截断。
    """
    stages = layout.get("stages") or {}
    act = act_id_of(stage_id)
    order: list[str] = []
    seen: set[str] = set()

    def visit(current: str) -> None:
        info = stages.get(current)
        if not isinstance(info, dict):
            return
        for parent in info.get("unlock") or []:
            if parent in seen or act_id_of(parent) != act or parent not in stages:
                continue
            seen.add(parent)
            visit(parent)
            order.append(parent)

    visit(str(stage_id or ""))
    return order


def zone_chain(layout: dict[str, Any], zone_id: str) -> list[str]:
    """一个区域里的全部关，按解锁先后排（前置越多越靠后）。"""
    stages = layout.get("stages") or {}
    members = [
        stage_id
        for stage_id, info in stages.items()
        if isinstance(info, dict) and info.get("zone_id") == zone_id
    ]
    return sorted(members, key=lambda stage_id: (len(ancestors(layout, stage_id)), stage_id))


def _skland_zone_chain(layout: dict[str, Any], act_id: str, zone_id: str) -> list[str]:
    """森空岛的区域 → 游戏数据里的关卡链。

    活动进复刻后，游戏数据把关卡挪到 `act46sre_zone2` 这样的区域，森空岛仍报
    `act46side_zone2`。编号不能直接换：`act18d3` 的关就在 `act11sre_zone1` 里。
    所以按「这个活动的关所在、序号相同的区域」找，找到的不唯一或混了别的活动就当不知道。
    """
    chain = zone_chain(layout, zone_id)
    if chain:
        return chain
    suffix = f"_{zone_id.rsplit('_', 1)[-1]}"
    candidates = {
        str(info.get("zone_id") or "")
        for stage_id, info in (layout.get("stages") or {}).items()
        if isinstance(info, dict)
        and act_id_of(stage_id) == act_id
        and str(info.get("zone_id") or "").endswith(suffix)
    }
    if len(candidates) != 1:
        return []
    chain = zone_chain(layout, candidates.pop())
    return chain if all(act_id_of(stage_id) == act_id for stage_id in chain) else []


def skland_cleared(layout: dict[str, Any], roster: dict[str, Any] | None, act_id: str) -> set[str]:
    """森空岛按区域给的 `clearedStage` → 具体哪些关已经过了。

    解锁是一条链，所以过了的关一定是区域链的前 `clearedStage` 个。只在森空岛的
    `totalStage` 与游戏数据里这个区域的关数**完全相等**时才信它，对不上就当不知道。
    """
    progress = (roster or {}).get("activity_progress") if isinstance(roster, dict) else None
    zones = progress.get(act_id) if isinstance(progress, dict) else None
    cleared: set[str] = set()
    for zone in zones or []:
        if not isinstance(zone, dict):
            continue
        chain = _skland_zone_chain(layout, act_id, str(zone.get("zoneId") or ""))
        try:
            total = int(zone.get("totalStage") or 0)
            done = int(zone.get("clearedStage") or 0)
        except (TypeError, ValueError):
            continue
        if not chain or total != len(chain) or not 0 <= done <= total:
            continue
        cleared.update(chain[:done])
    return cleared
