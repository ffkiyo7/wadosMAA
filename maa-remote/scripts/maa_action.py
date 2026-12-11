#!/usr/bin/env python3
"""The only permitted mutation and dispatch entry point for the MAA plan."""

from __future__ import annotations

import fcntl
import json
import os
import re
import secrets
import signal
import subprocess
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

if TYPE_CHECKING:
    from typing import TypeGuard  # 3.10+，只在注解里用（见 maa_common）

import maa_common
import maa_copilot
import maa_gamedata
import maa_notify
import maa_playcover
import maa_schedule
import maa_settings
import maa_upstream
from maa_common import (
    BUTTONS_PATH,
    DEFAULTS_PATH,
    DEFAULT_MANUAL_RUN_BLACKOUT_MINUTES,
    LAST_RUN_PATH,
    LAST_RUN_SCHEMA_VERSION,
    MANUAL_RUN_BUTTON_PREFIX,
    MANUAL_RUN_PATH,
    MANUAL_RUN_SCHEMA_VERSION,
    MANUAL_RUN_TTL,
    PLAN_PATH,
    PLAN_PHASES,
    PLAN_SCHEMA_VERSION,
    PHASE_NAMES,
    PLAN_SESSION_FIELDS,
    SCRIPTS_DIR,
    WATCH_PATH,
    Config,
    Plan,
    PlanFile,
    PlanPhase,
    SessionOverride,
    action_entry,
    action_source,
    atomic_write_json,
    check_schema,
    discord_request,
    discord_token,
    effective_plan,
    is_app_source,
    is_plan_phase,
    is_run_locked,
    lock_holder_text,
    run_lock_holder,
    load_config,
    load_json,
    maa_subprocess_env,
    medicine_label,
    normalize_plan,
    now_beijing,
    plan_stage_label,
    record_skip_change,
    require_executable,
    retire_discord_components,
    session_label,
    session_time,
    session_within,
    state_lock,
)


STAGE_PATTERN = re.compile(r"^[A-Za-z0-9]{1,8}-\d{1,2}$")
ACTIVITY_STAGE_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,30}-\d{1,2}$")
# 场次的中文说法。只有这两个场次能被覆盖；`now` 是手动场，没有覆盖可写——
# 它的关来自选关卡（`manual_run.json`，PLAN_MANUAL_RUN.md M4），不进 `plan.json`。


def phase_label(phase: str, config: Config | None = None) -> str:
    """「早场（08:00）」：时间按 `config.session_schedule`，不再写死。"""
    cfg: Config = config if config is not None else load_config()
    hhmm = session_time(cfg, phase)
    name = PHASE_NAMES.get(phase, "本场")
    return f"{name}（{hhmm}）" if hhmm else name


class Reply(tuple[Any, ...]):
    """一条回执（§12.1）：解包照旧是 `(ok, message)` 或 `(ok, message, data)`，另外带两样东西：

    - `code`：稳定的短码，给程序判断（GUI 按它分支，不去比对 `message` 的措辞）；
    - `detail`：给开发者 / 日志的原始信息（异常文本、路径、对齐细节），不给玩家看。

    `message` 只写给玩家看的一句话（`test_ui_copy` 扫禁用词）。用 `done()` / `refuse()` 造。
    """

    code: str
    detail: str

    def __new__(cls, items: tuple[Any, ...], code: str, detail: str = "") -> Reply:
        reply = super().__new__(cls, items)
        reply.code = code
        reply.detail = detail
        return reply


def done(code: str, message: str, data: dict[str, Any] | None = None, *, detail: str = "") -> Reply:
    """成功的回执；带 `data`（GUI 专用命令）就是三元组。"""
    items: tuple[Any, ...] = (True, message) if data is None else (True, message, data)
    return Reply(items, code, detail)


def refuse(code: str, message: str, data: dict[str, Any] | None = None, *, detail: str = "") -> Reply:
    """失败的回执：`message` 说为什么不行、能做什么；技术细节放 `detail`。"""
    items: tuple[Any, ...] = (False, message) if data is None else (False, message, data)
    return Reply(items, code, detail)


def reply_code(reply: tuple[Any, ...]) -> str:
    """没用 `done()` / `refuse()` 造的旧回执（Discord 专用的几条命令）给个通用码。"""
    code = getattr(reply, "code", "")
    return code if isinstance(code, str) and code else ("ok" if reply[0] else "failed")


def reply_detail(reply: tuple[Any, ...]) -> str:
    detail = getattr(reply, "detail", "")
    return detail if isinstance(detail, str) else ""


DETAIL_LIMIT = 2000


def emit(
    ok: bool,
    message: str,
    data: dict[str, Any] | None = None,
    *,
    code: str = "",
    detail: str = "",
) -> None:
    """打一行回执 `{"ok", "code", "message", "detail"?, "data"?}`。

    Discord 的组件运行器只读 `ok` / `message`，整行不许超过 8192 字节；它也看不到 `detail`，
    所以不是 GUI 调的（`MAA_ACTION_SOURCE` 不是 gui）就把 `detail` 接在 `message` 后面，
    和改成三段之前 Discord 上看到的一样。带 `data` 的回执只有 GUI 读，不受这个上限；
    但 message 照样截。
    """
    detail = detail[:DETAIL_LIMIT]
    if detail and not is_app_source(action_source()):
        message = f"{message}\n（{detail}）"
    payload: dict[str, Any] = {"ok": ok, "code": code or ("ok" if ok else "failed"), "message": message}
    if detail:
        payload["detail"] = detail
    raw = json.dumps(payload, ensure_ascii=False)
    if len(raw.encode("utf-8")) > 7900:
        payload["message"] = message[:1800] + "\n…（已截断）"
        if detail:
            payload["detail"] = detail[:1000]
    if data is not None:
        payload["data"] = data
    print(json.dumps(payload, ensure_ascii=False))


def _activity_output_allows(stage: str, config: Config) -> bool:
    configured = config.get("activity_stages", [])
    if isinstance(configured, list) and stage in {str(item) for item in configured}:
        return True
    if not ACTIVITY_STAGE_PATTERN.fullmatch(stage):
        return False
    maa_bin = str(config.get("maa_bin", "/opt/homebrew/bin/maa"))
    try:
        result = subprocess.run(
            [maa_bin, "activity", "Official"],
            capture_output=True,
            text=True,
            timeout=0.7,
            check=False,
            env=maa_subprocess_env(config),
        )
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return False
    output = f"{result.stdout}\n{result.stderr}"
    token = re.compile(
        rf"(?<![A-Za-z0-9_-]){re.escape(stage)}(?![A-Za-z0-9_-])"
    )
    return result.returncode == 0 and bool(token.search(output))


def valid_stage(stage: str, config: Config) -> bool:
    return stage == "" or bool(STAGE_PATTERN.fullmatch(stage)) or _activity_output_allows(stage, config)


def valid_phase(phase: str) -> TypeGuard[PlanPhase]:
    """场次只接受 `am` / `pm`。值由登记表的 `select_args` / `args` 写死，不从 Discord 直通。"""
    return is_plan_phase(phase)


def _today_override() -> PlanFile:
    """当天的场次表，已按白名单过滤。

    结构是 `{date, sessions: {am: {...}, pm: {...}}, updated_at}`。日期不是今天、
    或磁盘上还是旧的按天格式（顶层 `stage` / `skip`），一律重置成空——
    旧格式一天后自然失效，不为它写迁移（四期 1a）。
    每个场次只保留 `PLAN_SESSION_FIELDS` 里的字段，其中 `stage_source` 是闸门：
    掉了它，用户点一次「跳过」就会让当天的自动定关被当成手动选择冻住。
    """
    now = now_beijing()
    current = check_schema("plan.json", load_json(PLAN_PATH, {}), PLAN_SCHEMA_VERSION)
    sessions: Any = {}
    if isinstance(current, dict) and current.get("date") == now.date().isoformat():
        sessions = current.get("sessions")
    kept: dict[str, SessionOverride] = {}
    if isinstance(sessions, dict):
        for phase in PLAN_PHASES:
            override = sessions.get(phase)
            if isinstance(override, dict):
                kept[phase] = cast(SessionOverride, {
                    key: override[key]
                    for key in PLAN_SESSION_FIELDS
                    if key in override
                })
    return {"date": now.date().isoformat(), "sessions": kept}


def _save_override(phase: PlanPhase, key: str, value: Any, **extra: Any) -> Plan:
    now = now_beijing()
    with state_lock():
        plan = _today_override()
        # 字段名由调用方写死（stage / skip / fight），这里按普通 dict 写。
        session = cast("dict[str, Any]", plan["sessions"].setdefault(phase, {}))  # pyright: ignore[reportTypedDictNotRequiredAccess]  # _today_override() 一定带 sessions
        session[key] = value
        session.update(extra)
        if key == "stage" and session.get("farming_fallback_stage") == value:
            # 后备关和主关一样就没有意义（`fallback_fight_plan()` 也不会用它）。
            session["farming_fallback_stage"] = ""
        session["source"] = action_source()
        session["updated_at"] = now.isoformat()
        plan["updated_at"] = now.isoformat()
        plan["schema_version"] = PLAN_SCHEMA_VERSION
        # There is deliberately no stone field in this write path.
        atomic_write_json(PLAN_PATH, plan)
    if is_app_source(action_source()):
        # K3：App 改了这一场的计划，Discord 上那张计划卡也要跟着变。PATCH 要建卡、
        # 可能算材料推荐，放进脱离会话的子进程，不占这条回执。
        _spawn_action(["plan", "refresh-card", phase])
    return effective_plan(phase=phase)


def _running_context() -> tuple[str, str]:
    state = check_schema(
        "last_run.json", load_json(LAST_RUN_PATH, {}), LAST_RUN_SCHEMA_VERSION, strict=False
    )
    if not isinstance(state, dict) or state.get("status") != "running":
        return "本场", "上次的本"
    phase = str(state.get("phase", "now"))
    phase_label = {"am": "早场", "pm": "晚场", "now": "手动日常"}.get(phase, "本场")
    plan = state.get("plan", {})
    stage = plan_stage_label(plan if isinstance(plan, dict) else {})
    return phase_label, stage


def _confirmation(plan: Plan, was_running: bool, phase: PlanPhase) -> str:
    """一句回执：改的是**哪一场**、另一场不受影响、正在跑的那场不被打断。"""
    now = now_beijing()
    stage = plan_stage_label(plan)
    medicine = medicine_label(str(plan.get("medicine", "none")))
    label = phase_label(phase)
    other = "、".join(
        phase_label(other_phase) for other_phase in PLAN_PHASES if other_phase != phase
    )
    if plan.get("skip"):
        # 这条回执对 set-stage 和 skip-today 通用，所以跳过时也报一下这场记的关：
        # 用户改完关才发现本场是跳过的，总比到点没跑再来问强。
        target = (
            f"今天（{now.month}/{now.day}）的{label}已设为跳过"
            f"（本场记的关是 {stage}，恢复后生效）；"
            f"{other}不受影响，说「现在跑」也仍然可以手动开一场。"
        )
    elif not (plan.get("tasks") or {}).get("fight", True):
        target = (
            f"今天（{now.month}/{now.day}）的{label}不刷理智（剿灭也不打），"
            f"基建 / 公招 / 商店 / 领奖照常；{other}不受影响。"
        )
    else:
        target = (
            f"今天（{now.month}/{now.day}）的{label}刷 {stage}，{medicine}；"
            f"{other}不受影响。"
        )
    if was_running:
        running_label, running_stage = _running_context()
        return f"{running_label}正在跑 {running_stage}，不打断它；{target}"
    return target


def _reject_phase(phase: str) -> tuple[bool, str]:
    return refuse("bad_phase", f"只能改早场（am）或晚场（pm），收到 {phase[:20]!r}。")


def set_stage(stage: str, phase: str) -> tuple[bool, str]:
    if not valid_phase(phase):
        return _reject_phase(phase)
    config = load_config()
    if not valid_stage(stage, config):
        return refuse(
            "bad_stage",
            "关卡不在白名单：只接受常规关卡格式（如 CE-6、1-7）、空串（上次的本）"
            "或当前活动关。碎石设置永远不受支持。",
        )
    was_running = is_run_locked()
    # 标成 discord：当天这一场的自动定关不再覆盖它（`maa_plan_card.apply_auto_stage()`）。
    # 同时**清掉 drops 上限**：那是给缺口第一名算的，换了关就不成立了；手动选的关一律
    # 打到理智不足为止（四期步骤 3b）。没有上限就不渲染第二个刷理智块（#44），所以
    # **当天自动算出的后备关留着**（#71）：手动选的关一次没打成（代理失误 / 空跑）时
    # 照样改刷后备关，理智不白挂。和新关相同的后备关由 `_save_override()` 清掉。
    plan = _save_override(
        phase,
        "stage",
        stage,
        stage_source="discord",
        farming_drops={},
    )
    return done("stage_set", _confirmation(plan, was_running, phase))


def set_medicine(value: str) -> tuple[bool, str]:
    del value
    return False, "理智规则已固定：普通理智药 0，只自动使用临期药，碎石 0。"


def skip_today(value: str, phase: str) -> tuple[bool, str]:
    if value not in {"on", "off"}:
        return refuse("bad_value", "skip-today 只接受 on 或 off。")
    if not valid_phase(phase):
        return _reject_phase(phase)
    was_running = is_run_locked()
    plan = _save_override(phase, "skip", value == "on")
    # `plan.json` 每天被覆盖：谁、什么时候、从哪个入口设的跳过另记一行，被跳过的那一场
    # 的索引行据此写 `detail`（`maa_daily`）。写不进去不挡跳过。
    record_skip_change(phase, value == "on", at=now_beijing(), entry=action_entry())
    return done("skip_set", _confirmation(plan, was_running, phase))


def fight_today(value: str, phase: str) -> tuple[bool, str]:
    """`plan fight <on|off> <am|pm>`：今天这一场清不清理智（off = 只收菜）。"""
    if value not in {"on", "off"}:
        return refuse("bad_value", "fight 只接受 on 或 off。")
    if not valid_phase(phase):
        return _reject_phase(phase)
    was_running = is_run_locked()
    plan = _save_override(phase, "fight", value == "on")
    return done("fight_set", _confirmation(plan, was_running, phase))


def show_plan() -> tuple[bool, str]:
    """两场各念一遍：刷什么、关是谁定的、跳不跳。"""
    origins = {"auto": "按材料缺口自动定的", "discord": "你手动选的"}
    lines: list[str] = []
    for phase in PLAN_PHASES:
        plan = effective_plan(phase=phase)
        origin = origins.get(str(plan.get("stage_source") or ""), "默认关")
        status = "跳过" if plan.get("skip") else (
            "照常执行" if (plan.get("tasks") or {}).get("fight", True)
            else "不清理智，只收菜（基建 / 公招 / 商店 / 领奖）"
        )
        lines.append(
            f"· {phase_label(phase)}：{plan_stage_label(plan)}（{origin}）；{status}"
        )
    return (
        True,
        "今天的计划：\n"
        + "\n".join(lines)
        + f"\n理智药：{medicine_label('expiring')}；碎石：0。",
    )


# ---------------------------------------------------------------------------
# 手动场（「现在跑」）：先发选关卡，选了才派发，10 分钟不选作废（PLAN_MANUAL_RUN.md）
# ---------------------------------------------------------------------------

MANUAL_RUN_CARD_TITLE = "🎯 手动场选关"
MANUAL_RUN_PENDING_TEXT = "计算中…"


def manual_run_blackout_reason(
    config: Config, at: datetime | None = None
) -> str | None:
    """定时场优先（M10）：距下一场开着的定时场不足 N 分钟，手动场不发卡也不派发。

    与 `_copilot_blackout_reason()` 同构但另开配置键：手动日常一场约 14 分钟，
    加上卡片 10 分钟有效期，默认 30 比抄作业的 25 宽。0 = 关闭。
    """
    minutes = max(
        0,
        int(config.get("manual_run_blackout_minutes", DEFAULT_MANUAL_RUN_BLACKOUT_MINUTES)),
    )
    if minutes == 0:
        return None
    hit = session_within(config, minutes, at or now_beijing())
    if hit:
        return (
            f"{session_label(config, hit[0])} 就要开始了（不到 {minutes} 分钟），"
            "等它结束后再手动开始。"
        )
    return None


def _load_manual_run() -> dict[str, Any]:
    state = check_schema(
        "manual_run.json", load_json(MANUAL_RUN_PATH, {}), MANUAL_RUN_SCHEMA_VERSION
    )
    return state if isinstance(state, dict) else {}


def _save_manual_run(state: dict[str, Any]) -> None:
    """写 `manual_run.json`，带上格式版本号。调用方持 `state_lock()`。"""
    state["schema_version"] = MANUAL_RUN_SCHEMA_VERSION
    atomic_write_json(MANUAL_RUN_PATH, state)


def _manual_run_custom_id(token: str) -> str:
    return f"{MANUAL_RUN_BUTTON_PREFIX}{token}:stage-select"


def _manual_run_components(
    choices: list[list[str]] | list[tuple[str, str, str]],
    token: str,
    recommended: str | None = None,
) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
    """选关卡的一行下拉 + 它的登记项。

    选项与早晚场卡同源（`maa_plan_card._stage_choices()`，M2），但**没有 `default`**：
    这张卡的意义就是强制用户选（M1）。值仍是不透明 `choice:N`，argv 写死在登记表里
    （不变量 #8）。`recommended` 只影响 emoji（🎯 标缺口推荐，M8），不预选。
    """
    select_args: dict[str, list[str]] = {}
    options: list[dict[str, Any]] = []
    for index, (label, stage, description) in enumerate(choices):
        value = f"choice:{index}"
        options.append(
            {
                "label": str(label)[:100],
                "value": value,
                "description": str(description)[:100],
                "emoji": {"name": "🎯" if recommended is not None and stage == recommended else "▫️"},
            }
        )
        select_args[value] = ["run", "start", str(stage), token]
    custom_id = _manual_run_custom_id(token)
    rows = [
        {
            "type": 1,
            "components": [
                {
                    "type": 3,
                    "custom_id": custom_id,
                    "placeholder": "🎯 选这次手动场要刷的关（选中即开跑）",
                    "min_values": 1,
                    "max_values": 1,
                    "options": options,
                }
            ],
        }
    ]
    entries = {
        custom_id: {
            "kind": "exec",
            "script": "maa_action.py",
            "select_args": select_args,
        }
    }
    return rows, entries


def _manual_run_embed(
    state: dict[str, Any], *, footer: str = "", color: int = 0x5865F2
) -> dict[str, Any]:
    try:
        deadline = f"{datetime.fromisoformat(str(state.get('expires_at'))):%H:%M}"
    except (TypeError, ValueError):
        deadline = "10 分钟"
    recommendation = str(state.get("recommendation") or MANUAL_RUN_PENDING_TEXT)
    return {
        "title": MANUAL_RUN_CARD_TITLE,
        "description": (
            "从下拉选一关＝**立刻**开一场手动日常（基建 / 公招 / 商店 / 奖励照跑）。\n"
            f"不选的话 **{deadline}** 后这张卡作废，要跑得重新说「现在跑」。\n"
            "手动场不看早晚场卡上的选择；设了跳过也照跑；手动选的关不带掉落上限，打到理智不足为止。"
        ),
        "color": color,
        "fields": [{"name": "缺口推荐", "value": recommendation[:1024], "inline": False}],
        "footer": {"text": footer or f"{deadline} 前有效 · 定时场前 30 分钟内不接受"},
        "timestamp": str(state.get("created_at") or now_beijing().isoformat()),
    }


def _manual_run_message_patch(
    config: Config, state: dict[str, Any], payload: dict[str, Any]
) -> bool:
    channel_id = str(config.get("channel_id") or "")
    message_id = str(state.get("message_id") or "")
    if not channel_id.isdigit() or not message_id.isdigit():
        return False
    discord_request(
        discord_token(),
        "PATCH",
        f"/channels/{channel_id}/messages/{message_id}",
        payload,
    )
    return True


def _retire_manual_run(
    config: Config, status: str, footer: str
) -> dict[str, Any] | None:
    """把当前 `pending` 请求收成 `status`：状态 → 删登记 → 收卡片组件。

    返回收掉的请求（没有 pending 请求返回 None）。Discord PATCH 失败会抛，
    调用方决定是进回执尾巴还是吞掉——本地登记在抛之前已经删干净。
    """
    with state_lock():
        state = _load_manual_run()
        if state.get("status") != "pending":
            return None
        state["status"] = status
        state["updated_at"] = now_beijing().isoformat()
        _save_manual_run(state)
        registry = load_json(BUTTONS_PATH, {})
        if isinstance(registry, dict):
            for custom_id in [k for k in registry if k.startswith(MANUAL_RUN_BUTTON_PREFIX)]:
                registry.pop(custom_id)
            atomic_write_json(BUTTONS_PATH, registry)
    _manual_run_message_patch(
        config,
        state,
        {"embeds": [_manual_run_embed(state, footer=footer, color=0x99AAB5)], "components": []},
    )
    return state


def _spawn_action(args: list[str]) -> None:
    """派一个脱离会话的 `maa_action.py` 子进程（不受 Hermes exec 的 20s 限制）。"""
    subprocess.Popen(
        [sys.executable, str(Path(__file__).resolve()), *args],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
        close_fds=True,
    )


def _skipped_sessions_note() -> str:
    # 跳过是按场次的（D2），所以这里要逐场看，不能再说「今天设了跳过」。
    skipped = [
        phase_label(phase)
        for phase in PLAN_PHASES
        if effective_plan(phase=phase).get("skip")
    ]
    return f"（今天的{'、'.join(skipped)}设了跳过，手动场照跑）" if skipped else ""


def run_now() -> tuple[bool, str]:
    """「现在跑」→ 发一张选关卡（M-b）。不开跑；开跑在 `run_start()`。"""
    from maa_plan_card import _stage_choices

    if is_run_locked():
        phase, stage = _running_context()
        return False, f"{phase}已经在跑 {stage}，没有重复启动。"
    config = load_config()
    reason = manual_run_blackout_reason(config)
    if reason:
        return False, f"⛔ {reason}"
    script = SCRIPTS_DIR / "maa_daily.py"
    if not script.is_file():
        return False, "maa_daily.py 尚未部署。"
    try:
        require_executable(config, "maa_bin", "/opt/homebrew/bin/maa", "maa-cli")
        maa_playcover.verify_game_installed(config)
    except RuntimeError as exc:
        return False, f"暂时不能运行：{exc}"
    channel_id = str(config.get("channel_id", "")).strip()
    if not channel_id.isdigit():
        return False, "config.json 中尚未配置 Discord channel_id。"

    warning = ""
    # 先收旧卡（状态 → 登记 → 组件），再写新登记、再发新卡（不变量 #14b）。
    try:
        _retire_manual_run(config, "superseded", "已被新的选关卡取代")
    except Exception as exc:  # noqa: BLE001 — (c) 收旧选关卡尽力而为，失败只附在回执里
        warning = f"；上一张选关卡收起失败：{type(exc).__name__}: {exc}"

    now = now_beijing()
    token = _new_search_token()
    choices = [list(choice) for choice in _stage_choices(effective_plan(phase="now"), config)]
    rows, entries = _manual_run_components(choices, token)
    state = {
        "token": token,
        "status": "pending",
        "stage": "",
        "choices": choices,
        "recommendation": "",
        "recommended_stage": "",
        "message_id": "",
        "created_at": now.isoformat(),
        "expires_at": (now + MANUAL_RUN_TTL).isoformat(),
        "updated_at": now.isoformat(),
    }
    with state_lock():
        registry = load_json(BUTTONS_PATH, {})
        if not isinstance(registry, dict):
            raise RuntimeError("共享按钮登记表格式错误")
        for custom_id in [k for k in registry if k.startswith(MANUAL_RUN_BUTTON_PREFIX)]:
            registry.pop(custom_id)
        registry.update(entries)
        atomic_write_json(BUTTONS_PATH, registry)
    message = discord_request(
        discord_token(),
        "POST",
        f"/channels/{channel_id}/messages",
        {
            "embeds": [_manual_run_embed(state)],
            "components": rows,
            "allowed_mentions": {"parse": []},
        },
    )
    state["message_id"] = str(message.get("id", "")) if isinstance(message, dict) else ""
    with state_lock():
        _save_manual_run(state)
    # 过期哨兵（M-d，尽力而为的 UI 清理）与缺口推荐补写（M-g，可能要查森空岛）
    # 都是脱离会话的子进程，不占这个 20s 进程。
    _spawn_action(["run", "expire", token, "--after", str(int(MANUAL_RUN_TTL.total_seconds()))])
    _spawn_action(["run", "recommend", token])
    deadline = f"{now + MANUAL_RUN_TTL:%H:%M}"
    return (
        True,
        f"🎯 已发手动场选关卡{_skipped_sessions_note()}，从下拉选一关即开跑；"
        f"{deadline} 前不选就作废{warning}。",
    )


def run_start(stage: str, token: str) -> tuple[bool, str]:
    """卡上选了关 → 校验 → 派发 `maa_daily.py now <token>`（M-c）。只由登记表触发。"""
    state = _load_manual_run()
    if (
        not maa_copilot.SEARCH_TOKEN_RE.fullmatch(token or "")
        or state.get("token") != token
        or state.get("status") != "pending"
    ):
        return False, "这张选关卡已失效，请再说一次「现在跑」。"
    config = load_config()
    now = now_beijing()
    try:
        expires_at = datetime.fromisoformat(str(state.get("expires_at")))
    except (TypeError, ValueError):
        expires_at = now - timedelta(seconds=1)
    if now > expires_at:
        # 硬闸门：哨兵晚到、adapter 重放、旧登记残留都拦在这里。
        warning = ""
        try:
            _retire_manual_run(config, "expired", "⌛ 已过期，重新说「现在跑」")
        except Exception as exc:  # noqa: BLE001 — (c) 过期卡收起尽力而为，失败只附在回执里
            warning = f"（卡片收起失败：{type(exc).__name__}: {exc}）"
        return False, f"⌛ 这张选关卡已过期（{expires_at:%H:%M}），请再说一次「现在跑」。{warning}"
    if not valid_stage(stage, config):
        return False, "关卡不在白名单：只接受常规关卡格式（如 CE-6、1-7）、空串（上次的本）或当前活动关。"
    if is_run_locked():
        phase, running = _running_context()
        return False, f"{phase}已经在跑 {running}，等它结束后再选（这张卡 {expires_at:%H:%M} 前有效）。"
    reason = manual_run_blackout_reason(config, now)
    if reason:
        return False, f"⛔ {reason}"
    script = SCRIPTS_DIR / "maa_daily.py"
    if not script.is_file():
        return False, "maa_daily.py 尚未部署。"
    try:
        require_executable(config, "maa_bin", "/opt/homebrew/bin/maa", "maa-cli")
        maa_playcover.verify_game_installed(config)
    except RuntimeError as exc:
        return False, f"暂时不能运行：{exc}"

    with state_lock():
        state = _load_manual_run()
        if state.get("token") != token or state.get("status") != "pending":
            return False, "这张选关卡已失效，请再说一次「现在跑」。"
        state["status"] = "dispatched"
        state["stage"] = stage
        state["dispatched_at"] = now.isoformat()
        state["updated_at"] = now.isoformat()
        _save_manual_run(state)
        registry = load_json(BUTTONS_PATH, {})
        if isinstance(registry, dict):
            for custom_id in [k for k in registry if k.startswith(MANUAL_RUN_BUTTON_PREFIX)]:
                registry.pop(custom_id)
            atomic_write_json(BUTTONS_PATH, registry)
    warning = ""
    try:
        _manual_run_message_patch(
            config,
            state,
            {
                "embeds": [
                    _manual_run_embed(
                        state, footer=f"▶️ 已选 {plan_stage_label(state)}，手动场已派发", color=0x57F287
                    )
                ],
                "components": [],
            },
        )
    except Exception as exc:  # noqa: BLE001 — (c) 收卡尽力而为，手动场照样派发，失败只附在回执里
        warning = f"；卡片收起失败：{type(exc).__name__}: {exc}"
    subprocess.Popen(
        [sys.executable, str(script), "now", token],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
        close_fds=True,
    )
    return (
        True,
        f"▶️ 手动日常开始了，刷 {plan_stage_label(state)}（不带掉落上限，打到理智不足为止）"
        f"{_skipped_sessions_note()}；进度稍后发到频道{warning}。",
    )


# 「这一次」的环节开关（K12）：`tasks.*` 五项加剿灭。只对这一场手动场生效，不进 plan.json。
LOCAL_RUN_SWITCHES = (*maa_common.DEFAULT_TASKS, "annihilation")


def _local_run_switches(raw: str) -> dict[str, bool]:
    try:
        value = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(f"要做的事格式不对：{exc.msg}") from exc
    if not isinstance(value, dict) or set(value) - set(LOCAL_RUN_SWITCHES):
        raise ValueError(f"要做的事只接受 {' / '.join(LOCAL_RUN_SWITCHES)}")
    if any(not isinstance(item, bool) for item in value.values()):
        raise ValueError("要做的事只能是开或关")
    switches = {key: bool(value.get(key, True)) for key in LOCAL_RUN_SWITCHES}
    if not any(switches[key] for key in maa_common.DEFAULT_TASKS):
        raise ValueError("要做的事全关了，这次什么都不做")
    return switches


def run_choices() -> tuple[bool, str, dict[str, Any]]:
    """GUI「一键长草」页的选项：关卡和选关卡同源（`_stage_choices()`，K12），外加当前能不能开。"""
    from maa_plan_card import _stage_choices, current_activity

    config = load_config()
    choices = [
        {"label": label, "stage": stage, "description": description}
        for label, stage, description in _stage_choices(effective_plan(phase="now"), config)
    ]
    busy = maa_common.lock_holder_text(maa_common.run_lock_holder()) if is_run_locked() else ""
    blackout = manual_run_blackout_reason(config) or ""
    return done("choices", f"可选 {len(choices)} 关。", {
        "choices": choices,
        "switches": list(LOCAL_RUN_SWITCHES),
        "task_names": {**TASK_NAMES, "annihilation": "剿灭"},
        "busy": busy,
        "blackout": blackout,
        "activity": current_activity(config),
    })


def run_local(stage: str, raw_switches: str, *flags: str) -> tuple[bool, str, dict[str, Any]]:
    """Wado's MAA 的「开始」（K4 / K12）：不发选关卡，直接按 GUI 给的关和环节派发。

    走的是和选关卡同一条路：写 `manual_run.json`（`dispatched` + 这一次的 `tasks`）→
    `maa_daily.py now <token>`。所以照样持 `run.lock`、摆窗口、截图核验、发 Discord 开跑和战报；
    参数只对这一场生效，不进 `plan.json`（M4）。定时场优先照旧（M10）；`--force` 只跳过这一条，
    由 GUI 在用户确认后传，锁冲突永远不能强行。
    """
    force = "--force" in flags
    if set(flags) - {"--force"}:
        return refuse("bad_args", "只认 --force 一个选项。", {})
    config = load_config()
    if not valid_stage(stage, config):
        return refuse(
            "bad_stage",
            "关卡不在白名单：只接受常规关卡格式（如 CE-6、1-7）、空串（上次的本）或当前活动关。",
            {},
        )
    try:
        switches = _local_run_switches(raw_switches)
    except ValueError as exc:
        return refuse("bad_switches", str(exc), {})
    if is_run_locked():
        busy = maa_common.lock_holder_text(maa_common.run_lock_holder())
        if busy:
            return refuse("busy", f"{busy}正在用游戏，等它结束后再开。", {"blocked": "locked", "holder": busy})
        phase, running = _running_context()
        return refuse("busy", f"{phase}已经在跑 {running}，等它结束后再开。", {"blocked": "locked"})
    now = now_beijing()
    reason = manual_run_blackout_reason(config, now)
    if reason and not force:
        return refuse("session_soon", f"⛔ {reason}", {"blocked": "blackout", "reason": reason})
    script = SCRIPTS_DIR / "maa_daily.py"
    if not script.is_file():
        return refuse("not_installed", "还没装好，暂时不能开始。", {}, detail=f"{script} 不存在")
    try:
        require_executable(config, "maa_bin", "/opt/homebrew/bin/maa", "maa-cli")
        maa_playcover.verify_game_installed(config)
    except RuntimeError as exc:
        return refuse("not_ready", "游戏或 MAA 还没准备好，暂时不能开始。", {}, detail=str(exc))
    warning = ""
    try:
        # Discord 上还挂着一张没选的选关卡：收掉，免得两边各派一场。
        _retire_manual_run(config, "superseded", "已被 Wado's MAA 的手动日常取代")
    except Exception as exc:  # noqa: BLE001 — (c) 收卡尽力而为，本地状态已先改掉
        warning = f"{type(exc).__name__}: {exc}"
    token = _new_search_token()
    tasks = {key: switches[key] for key in maa_common.DEFAULT_TASKS}
    state: dict[str, Any] = {
        "token": token,
        "status": "dispatched",
        "stage": stage,
        "tasks": tasks,
        "annihilation": switches["annihilation"],
        "source": action_source(),
        "forced": bool(reason) and force,
        "created_at": now.isoformat(),
        "dispatched_at": now.isoformat(),
        "updated_at": now.isoformat(),
        "expires_at": (now + MANUAL_RUN_TTL).isoformat(),
    }
    with state_lock():
        _save_manual_run(state)
    subprocess.Popen(
        [sys.executable, str(script), "now", token],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
        close_fds=True,
    )
    skipped = [TASK_NAMES[key] for key in maa_common.DEFAULT_TASKS if not tasks[key]]
    if not switches["annihilation"] and tasks["fight"]:
        skipped.append("剿灭")
    tail = f"，跳过{'、'.join(skipped)}" if skipped else ""
    forced = "（日常就要开始了，已确认仍然开始）" if state["forced"] else ""
    has_discord = str(config.get("channel_id") or "").strip().isdigit()
    notify_tail = (
        f"进度稍后发到 Discord{'；Discord 上那张旧的选关卡没收起来，不用管它' if warning else ''}。"
        if has_discord
        else "完成后会推送战报。"
    )
    return done(
        "run_started",
        f"▶️ 手动日常开始了，刷 {plan_stage_label(state)}{tail}{forced}；{notify_tail}",
        {"token": token, "stage": stage, "tasks": tasks, "annihilation": switches["annihilation"]},
        detail=f"收起旧选关卡失败：{warning}" if warning else "",
    )



def run_expire(token: str, after: int = 0) -> tuple[bool, str]:
    """到期收卡（M-d）。幂等：不是这个 token 的 pending 请求、或还没到期，就什么都不做。"""
    if after > 0:
        time.sleep(after)
    state = _load_manual_run()
    if state.get("token") != token or state.get("status") != "pending":
        return True, "没有待过期的选关卡。"
    try:
        expires_at = datetime.fromisoformat(str(state.get("expires_at")))
    except (TypeError, ValueError):
        expires_at = now_beijing()
    if now_beijing() < expires_at:
        return True, f"选关卡 {expires_at:%H:%M} 才到期。"
    config = load_config()
    retired = _retire_manual_run(config, "expired", "⌛ 已过期，重新说「现在跑」")
    return True, "⌛ 选关卡已过期并收起。" if retired else "没有待过期的选关卡。"


def run_recommend(token: str) -> tuple[bool, str]:
    """缺口推荐补写（M-g）：算完 PATCH 卡片，只在请求仍 pending 时写回。

    只由 `run_now()` 派发的脱离会话子进程调用；计算链与 07:50 建卡相同（D5 口径）。
    """
    from maa_plan_card import auto_stage, current_farming_result, farming_note

    config = load_config()
    recommended = ""
    try:
        result = current_farming_result(effective_plan(phase="now"), config)
        recommended, why = auto_stage(result)
        note = farming_note(result)
        if recommended:
            text = f"**{recommended}**" + (f" · {why}" if why else "")
        else:
            text = f"推荐暂不可用（{why or '缺口算不出来'}）"
        if note:
            text = f"{text}\n{note}"
    except Exception as exc:  # noqa: BLE001 — (c) 推荐是旁路信息（森空岛 / 缺口计算，失败形态不定），失败写成「暂不可用」
        text = f"推荐暂不可用（{type(exc).__name__}: {exc}）"
    with state_lock():
        state = _load_manual_run()
        if state.get("token") != token or state.get("status") != "pending":
            return True, "选关卡已不在等待中，推荐不再写回。"
        state["recommendation"] = text[:1000]
        state["recommended_stage"] = recommended
        state["updated_at"] = now_beijing().isoformat()
        _save_manual_run(state)
    raw_choices = state.get("choices")
    choices = raw_choices if isinstance(raw_choices, list) else []
    rows, _entries = _manual_run_components(choices, token, recommended or None)
    _manual_run_message_patch(
        config, state, {"embeds": [_manual_run_embed(state)], "components": rows}
    )
    return True, f"缺口推荐已写回：{recommended or '暂不可用'}。"


def log_tail() -> tuple[bool, str]:
    state = check_schema(
        "last_run.json", load_json(LAST_RUN_PATH, {}), LAST_RUN_SCHEMA_VERSION, strict=False
    )
    if not isinstance(state, dict) or not state.get("status"):
        return True, "📋 还没有 MAA 执行结果。"
    summary = str(state.get("summary", "")).strip()
    # Existing state may have been produced by the pre-translation runner.
    # Rebuild it from the local log without ever exposing raw CLI lines.
    # 运行中 `log` 已指向本场还在追加的日志（§12.3），拿半截日志拼不出总结，不读。
    if not summary.startswith("🌟 总体：") and state.get("status") != "running":
        log_path = Path(str(state.get("log", "")))
        if log_path.is_file():
            from maa_daily import extract_summary

            raw = log_path.read_text(encoding="utf-8", errors="replace").splitlines()
            plan = state.get("plan", {})
            summary = extract_summary(
                raw,
                [],
                plan=cast(Plan, plan) if isinstance(plan, dict) else {},
                ok=state.get("status") == "success",
            )
    if not summary:
        summary = "🌟 总体：暂无可解析的执行明细"
    finished = str(state.get("finished_at", "")).replace("T", " ")[:19]
    when = f"（{finished}）" if finished else ""
    return True, f"📋 最近一次结果{when}\n{summary}"


# ---------------------------------------------------------------------------
# Copilot (prts.plus 抄作业) — all under 20s, real work goes to the worker
# ---------------------------------------------------------------------------

def valid_copilot_stage(
    name: str, config: Config
) -> tuple[str, str] | None:
    """Exact lookup in the local stage index; never guess aliases."""
    index = maa_copilot.load_stage_index(config)
    return maa_copilot.resolve_copilot_stage(name, index)


def _new_search_token() -> str:
    return secrets.token_hex(6)


def _search_path(token: str) -> Path:
    return maa_copilot.SEARCHES_DIR / f"{token}.json"


def _load_search(token: str) -> dict[str, Any] | None:
    if not maa_copilot.SEARCH_TOKEN_RE.fullmatch(token or ""):
        return None
    state = load_json(_search_path(token), None)
    return state if isinstance(state, dict) else None


def _mark_search_dispatch_failed(token: str, message: str) -> None:
    with state_lock():
        state = _load_search(token)
        if state is None or state.get("status") != "pending":
            return
        state["status"] = "failed"
        state["error"] = message[:400]
        state["finished_at"] = now_beijing().isoformat()
        atomic_write_json(_search_path(token), state)


def _invalidate_search_card(token: str, config: Config) -> str:
    changed, message_id = maa_copilot.supersede_search(token)
    if not changed:
        return ""
    try:
        retire_discord_components(config, message_id)
    except Exception as exc:  # noqa: BLE001 — (c) 登记已先作废，收按钮失败只附在回执里
        return f"；旧卡按钮收起失败但已不能执行：{type(exc).__name__}: {exc}"
    return ""


def _copilot_blackout_reason(config: Config, at: datetime | None = None) -> str | None:
    """Refuse to start a copilot run close to the next scheduled daily run."""
    minutes = max(0, int(config.get("copilot_blackout_minutes", 25)))
    if minutes == 0:
        return None
    hit = session_within(config, minutes, at or now_beijing())
    if hit:
        return (
            f"{session_label(config, hit[0])} 就要开始了（不到 {minutes} 分钟），"
            "等日常结束后再抄作业。"
        )
    return None


# Depot 的独立 cron 在北京时间 04:30 触发，到期时会持 run.lock 数分钟
# （不变量 #23）。自动作业避开这个窗口，免得两边互相抢锁、谁也跑不成。
DEPOT_WINDOW_START_MINUTES = 4 * 60 + 20
DEPOT_WINDOW_END_MINUTES = 5 * 60


DEFAULT_MIN_LEAD_MINUTES = 40


def min_lead_reason(config: Config, at: datetime | None = None) -> str | None:
    """距下一场日常还够不够**开新的一关**（四期 2c 的时间预算）。

    与 `copilot_blackout_minutes` 是两条不同的闸门：blackout 管「能不能开这一轮」，
    这条管「一轮里还能不能再开一关」——一关十来分钟，撞上早晚场会让日常
    抢不到锁。默认 40 分钟，比 blackout（25）宽，因为它要覆盖整关而不只是启动。
    watcher 派发前查一次（省得派出去立刻收尾），worker 每关开始前再查一次。
    """
    minutes = max(0, int(config.get("auto_copilot_min_lead_minutes", DEFAULT_MIN_LEAD_MINUTES)))
    if minutes == 0:
        return None
    hit = session_within(config, minutes, at or now_beijing())
    if hit:
        return (
            f"{session_label(config, hit[0])} 就要开始了（不到 {minutes} 分钟），"
            "这次抄作业到此为止，剩下的关下次再打。"
        )
    return None


def depot_window_reason(at: datetime | None = None) -> str | None:
    moment = at or now_beijing()
    minutes = moment.hour * 60 + moment.minute
    if DEPOT_WINDOW_START_MINUTES <= minutes < DEPOT_WINDOW_END_MINUTES:
        return "04:20–05:00 要清点仓库，这段时间不抄作业。"
    return None


def dispatch_blocker(
    config: Config, scheduled_at: str, at: datetime | None = None
) -> str:
    """还不能派发的原因；可以派发返回空串。**每一条都要能说出口**（护栏 4）。

    自动与手动共用这**一份**实现（不变量 #13）：watcher 每 tick 派发前查一次，
    手动 `start_copilot_search()` 写 `pending` 之前查一次、`cmd_search()` 搜完
    派发之前再查一次（搜索要跑 5~20s，可能刚好跨进 blackout）。
    """
    moment = at or now_beijing()
    if scheduled_at:
        try:
            ready = datetime.fromisoformat(scheduled_at)
        except ValueError:
            ready = moment
        if moment < ready:
            return f"等理智恢复到 {ready:%m-%d %H:%M}"
    for reason in (
        _copilot_blackout_reason(config),
        depot_window_reason(moment),
        min_lead_reason(config, moment),
        # 游戏已确认弹过「客户端版本已过时」：开了游戏也进不去（装了新版本自动放行）。
        maa_upstream.client_outdated_reason(config),
    ):
        if reason:
            return reason
    if is_run_locked():
        return f"{lock_holder_text(run_lock_holder()) or '另一个任务'}正在用游戏，等它结束"
    online, detail = maa_playcover.game_is_online(config)
    if online:
        return f"明日方舟正在运行：{detail}"
    return ""


def _format_scheduled_time(raw: str) -> str:
    """把排程 ISO 时间格式化成人类可读的北京时间（同日 `HH:MM`，跨日 `MM-DD HH:MM`）。"""
    text = raw.strip()
    if not text:
        return ""
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return text
    now = now_beijing()
    if dt.tzinfo is not None:
        dt = dt.astimezone(now.tzinfo)
    if dt.date() == now.date():
        return dt.strftime("%H:%M")
    return dt.strftime("%m-%d %H:%M")


def publish_round(
    token: str,
    entries: list[dict[str, Any]],
    config: Config,
    *,
    title: str,
    scheduled_at: str = "",
    note: str = "",
    pause_button: bool = False,
    notify: bool = True,
) -> str:
    """发一张「已排程」卡（有 Discord 配置时）并走 `maa_notify` 发出排程通知，返回 message_id。

    无 Discord 配置时跳过发排程卡与写 `BUTTONS_PATH`，返回 `""`，绝不抛异常。
    """
    if notify:
        body_parts = [f"共 {len(entries)} 项"]
        if scheduled_at:
            body_parts.append(f"预计 {_format_scheduled_time(scheduled_at)}")
        if note:
            body_parts.append(note[:300])
        maa_notify.notify(
            title,
            "\n".join(body_parts),
            level="passive",
            notification_id=f"copilot-round-{token}",
            url="wadosmaa://copilot",
        )

    channel_id = str(config.get("channel_id") or "").strip()
    if not channel_id.isdigit():
        return ""
    try:
        bot_token = discord_token()
    except Exception as exc:  # noqa: BLE001 — (c) 缺 Discord token 时降级跳过发卡（#63）
        print(f"publish_round 跳过 Discord 发卡：{exc}", file=sys.stderr, flush=True)
        return ""

    embed, components, registry = maa_copilot.build_scheduled_card(
        token, entries, title=title, scheduled_at=scheduled_at, note=note,
        pause_button=pause_button,
    )
    message = discord_request(
        bot_token,
        "POST",
        f"/channels/{channel_id}/messages",
        {"embeds": [embed], "components": components,
         "allowed_mentions": {"parse": []}},
    )
    message_id = str(message.get("id", "")) if isinstance(message, dict) else ""
    if not message_id.isdigit():
        raise RuntimeError("Discord 发卡响应缺少消息编号")
    with state_lock():
        buttons = load_json(BUTTONS_PATH, {})
        if not isinstance(buttons, dict):
            raise RuntimeError("共享按钮登记表格式错误")
        maa_copilot.prune_search_buttons(token, buttons)
        buttons.update(registry)
        atomic_write_json(BUTTONS_PATH, buttons)
    return message_id


def dispatch_batch(token: str) -> None:
    """把一轮交给 worker 的 `run-batch`。调用方先把状态原子改成 `queued`。

    手动（`copilot find` → 搜索 worker）与自动（watcher）**共用这一条派发口**，
    执行链因此只有一条（D14）。
    """
    worker = SCRIPTS_DIR / "maa_copilot_worker.py"
    if not worker.is_file():
        raise RuntimeError("maa_copilot_worker.py 尚未部署")
    subprocess.Popen(
        [sys.executable, str(worker), "run-batch", token],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
        close_fds=True,
    )


def new_round_token() -> str:
    return _new_search_token()


MAX_FIND_ARGS = 12
AREA_CODE_RE = re.compile(r"^(?P<area>[A-Za-z0-9]+(?:-[A-Za-z]+)?)-(?P<num>\d+)$")


def _area_codes(area: str, index: dict[str, Any]) -> list[str]:
    """`YW-EX` → `YW-EX-1 … YW-EX-8`（按编号排）。只认索引里真有的代号，不猜。"""
    area = str(area or "").strip()[:40]
    codes = []
    for code in (index.get("codes") or {}):
        match = AREA_CODE_RE.fullmatch(str(code))
        if match and match.group("area") == area:
            codes.append((int(match.group("num")), str(code)))
    return [code for _num, code in sorted(codes)]


def _required_stage_modes(
    code: str,
    stage_id: str,
    prefix: str,
    config: Config,
    index: dict[str, Any] | None = None,
    layout: dict[str, Any] | None = None,
) -> tuple[str, ...]:
    import maa_clearing

    stage_index = index if index is not None else maa_copilot.read_cached_stage_index()
    gd_layout = layout if layout is not None else maa_gamedata.load_layout()
    has_raid = maa_copilot.stage_has_raid(stage_id, stage_index, gd_layout)
    return maa_clearing.required_modes(code, prefix, config, has_raid=has_raid)


def _expand_copilot_targets(
    names: list[str], config: Config, prefix: str, activity_key: str
) -> tuple[list[dict[str, Any]], str, str]:
    """手动参数 → `(targets, 拒绝理由, 提示)`；targets 是 `{stage, stage_id, modes}`。

    - 关卡代号：照原样排，已通的关也重打（「再打一遍 SR-6」）。
    - 区域代号（`YW-EX`、`YW`）：展开成这个区域的所有关，**跳过账本里已通的模式**，
      上游导航不到的关丢掉并写进提示。一轮里连着打，游戏只开一次。
    """
    layout = maa_gamedata.load_layout()
    checker = maa_copilot.copilot_nav_checker(config, prefix)
    targets: list[dict[str, Any]] = []
    notes: list[str] = []
    seen: set[str] = set()
    for name in names:
        resolved = valid_copilot_stage(name, config)
        if resolved is not None:
            stage_id, code = resolved
            if code in seen:
                continue
            supported, detail = checker(code)
            if not supported:
                where = "这一关" if len(names) == 1 else code
                return [], f"导航不到{where}，无法抄作业：{detail}", ""
            seen.add(code)
            modes = list(_required_stage_modes(code, stage_id, prefix, config, layout=layout))
            targets.append({"stage": code, "stage_id": stage_id, "modes": modes})
            continue
        index = maa_copilot.load_stage_index(config)
        area = _area_codes(name, index)
        if area and activity_key:
            ledger = maa_copilot.load_ledger(maa_copilot.ledger_path(activity_key))
            ledger_stages = (ledger or {}).get("stages") or {}
        else:
            ledger_stages = {}
        if not area:
            return [], (
                f"关卡 {str(name)[:40]} 不在本地关卡索引里；只接受当期活动关、主线、资源关，"
                "或活动区域（如 YW-EX）。"
            ), ""
        for code in area:
            if code in seen:
                continue
            seen.add(code)
            done = ledger_stages.get(code) if isinstance(ledger_stages, dict) else None
            stage_id = index["codes"][code]
            modes = [
                mode for mode in _required_stage_modes(code, stage_id, prefix, config, index, layout)
                if not (isinstance(done, dict) and done.get(mode))
            ]
            if not modes:
                continue
            supported, detail = checker(code)
            if not supported:
                notes.append(f"{code}：{detail}")
                continue
            targets.append({"stage": code, "stage_id": stage_id, "modes": modes})
    if not targets:
        if notes:
            return [], "导航不到这些关，无法抄作业：" + "；".join(notes)[:300], ""
        return [], "这些关账本里都已经通关了，没有要打的。", ""
    return targets, "", ("；跳过 " + "；".join(notes))[:300] if notes else ""


def start_copilot_search(stage: str, *more: str) -> tuple[bool, str, str | None]:
    """手动抄作业：写一份 `pending` 搜索并派后台 worker（<20s，不变量 #6）。

    可以一次给多关或一个区域（`YW-EX`），它们排进**同一轮**：游戏只开一次，
    活动关按解锁链连着打（`_run_activity_round()`）。

    模式按 D7 定：当期活动关普通 + 突袭，资源本 / 主线只有普通。
    **`config.copilot_raid_switch_task` 为空时突袭功能整体关闭**，活动关也只排普通。
    """
    config = load_config()
    from maa_plan_card import current_activity_key  # 和抄作业卡认同一期活动

    activity_key = current_activity_key(config)
    prefix = maa_copilot._activity_prefix(activity_key)
    targets, refusal, skip_note = _expand_copilot_targets(
        [stage, *more], config, prefix, activity_key
    )
    if refusal:
        return False, refusal, None
    first = targets[0]
    stage_id, code = first["stage_id"], first["stage"]
    in_activity = [bool(prefix and t["stage"].startswith(f"{prefix}-")) for t in targets]
    if len(set(in_activity)) > 1:
        return False, "当期活动关和资源本 / 主线不能排在同一轮，请分开选。", None
    worker = SCRIPTS_DIR / "maa_copilot_worker.py"
    if not worker.is_file():
        return False, "maa_copilot_worker.py 尚未部署。", None
    # 不变量 #13：手动路径同样过闸门，且**在写 `pending` 之前**——被挡就什么都不写、
    # 不派 worker，也不排程（手动轮没人替你重试，排下去只会烂在那里）。
    blocker = dispatch_blocker(config, "", now_beijing())
    if blocker:
        return False, f"{blocker}；请日常 / 对表结束后再点。", None
    # 突袭开关为空时 `required_modes()` 只会给出 `["normal"]`——手动路径同样不许排突袭。
    modes = first["modes"]
    token = _new_search_token()
    maa_copilot.ensure_private_dirs()
    state = {
        "token": token,
        "status": "pending",
        "stage": code,
        "stage_id": stage_id,
        "modes": modes,
        # 一轮多关：worker 逐关匹配作业，按顺序排进同一轮（`stage` / `stage_id` /
        # `modes` 仍是第一关，给只认单关的读者用）。
        "targets": targets,
        "entries": [],
        "message_id": None,
        "created_at": now_beijing().isoformat(),
        "expires_at": (now_beijing() + maa_copilot.SEARCH_TTL).isoformat(),
        "source": "discord",
        # 手动关也带 activity_key：执行前的活动复核靠它判「活动还在不在」。
        # 非活动关（资源本 / 主线）拿到的是空串，那一段复核整个跳过。
        "activity_key": activity_key if prefix and code.startswith(f"{prefix}-") else "",
    }
    atomic_write_json(_search_path(token), state)
    try:
        subprocess.Popen(
            [sys.executable, str(worker), "search", token],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            close_fds=True,
        )
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        detail = f"没能开始找作业，请稍后再试（{type(exc).__name__}: {exc}）"
        _mark_search_dispatch_failed(token, detail)
        return False, detail, None
    if len(targets) == 1:
        mode_text = "普通 + 突袭" if len(modes) > 1 else "普通"
        label = f"{code}（{mode_text}）"
    else:
        label = f"{len(targets)} 关（{code} … {targets[-1]['stage']}，同一轮连打）"
    return (
        True,
        f"🔍 正在为 {label}匹配作业；搜到就直接开跑，结果发到频道{skip_note}。",
        token,
    )


def copilot_find(stage: str, *more: str) -> tuple[bool, str]:
    ok, message, _token = start_copilot_search(stage, *more)
    return ok, message


MARK_MODE_ARGS = {"normal": ("normal",), "raid": ("raid",), "all": ("normal", "raid")}


def _ledger_target(stage: str) -> tuple[str, str, str, str, Config] | str:
    """`(关卡代号, stageId, 活动 key, 活动前缀, config)`，或一句拒绝理由。

    活动 key 的取法与 `start_copilot_search()` 完全一致：当期活动关落活动账本，
    非活动关（主线 / 资源本）落 `ledger-standalone.json`。取错文件就等于写进
    一本没人读的账。
    """
    config = load_config()
    resolved = valid_copilot_stage(stage, config)
    if resolved is None:
        return f"关卡 {stage[:40]} 不在本地关卡索引里；只接受当期活动关、主线或资源关。"
    stage_id, code = resolved
    from maa_plan_card import current_activity_key  # 和抄作业卡认同一期活动

    activity_key = current_activity_key(config)
    prefix = maa_copilot._activity_prefix(activity_key)
    if not (prefix and code.startswith(f"{prefix}-")):
        activity_key = ""
    return code, stage_id, activity_key, prefix, config


def copilot_mark_cleared(stage: str, mode_arg: str = "") -> tuple[bool, str]:
    """「SR-7 我自己打过了」→ 写进账本，自动排轮从此跳过这一关。

    不传模式时按 D7 取这一关**要打的模式**（突袭功能关着或该关无突袭时只有普通）；
    `normal` / `raid` / `all` 可以指定。只补空位，重复标记幂等。
    """
    target = _ledger_target(stage)
    if isinstance(target, str):
        return False, target
    code, stage_id, activity_key, prefix, config = target
    import maa_clearing

    mode_key = str(mode_arg or "").strip().lower()
    if mode_key and mode_key not in MARK_MODE_ARGS:
        return False, "模式只接受 normal / raid / all，不传则按当前规则取这一关要打的模式。"
    modes = MARK_MODE_ARGS.get(mode_key) or _required_stage_modes(code, stage_id, prefix, config)
    with state_lock():
        ledger, _note = maa_copilot.ensure_ledger(activity_key)
        marked = maa_copilot.mark_stage_cleared(ledger, code, modes)
        if marked:
            maa_copilot.save_ledger(ledger, maa_copilot.ledger_path(activity_key))
    labels = "、".join(
        maa_clearing.entry_label(maa_clearing.make_entry(code, mode)) for mode in marked
    )
    if not marked:
        return True, f"ℹ️ {code} 账本里已经记着通关了，没有改动。"
    if is_app_source(action_source()):
        return True, f"✅ 已把 {labels} 记为通关，自动抄作业不再排这一关。"
    return True, (
        f"✅ 已把 {labels} 记为手动通关；自动抄作业不再排这一关，"
        f"抄作业卡上会显示 ✅ 已通。标错了可用 `copilot unmark {code}` 撤销。"
    )


def copilot_unmark(stage: str) -> tuple[bool, str]:
    """撤销某关的通关记账（普通 + 突袭），下一轮自动排轮会重新考虑它。"""
    target = _ledger_target(stage)
    if isinstance(target, str):
        return False, target
    code, _stage_id, activity_key, _prefix, _config = target
    with state_lock():
        ledger = maa_copilot.load_ledger(maa_copilot.ledger_path(activity_key))
        cleared = maa_copilot.unmark_stage_cleared(ledger, code) if ledger else []
        if cleared and ledger:
            maa_copilot.save_ledger(ledger, maa_copilot.ledger_path(activity_key))
    if not cleared:
        return True, f"ℹ️ {code} 账本里本来就没有通关记录，没有改动。"
    if is_app_source(action_source()):
        return True, f"↩️ 已撤销 {code} 的通关记录，自动抄作业会重新考虑它。"
    return True, f"↩️ 已撤销 {code} 的通关记账（{'、'.join(cleared)}）；下一轮自动排轮会重新考虑它。"


def _copilot_card_components(
    options: list[tuple[str, str, str]],
) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
    """抄作业卡的一行下拉 + 它的登记项。值仍是不透明编号（不变量 #8）。"""
    if not options:
        # Discord 拒绝零选项的下拉；没有可抄的关就只发一览，不发控件。
        return [], {}
    select_args: dict[str, list[str]] = {}
    select_options: list[dict[str, Any]] = []
    for index, (label, stage, description) in enumerate(options):
        value = f"choice:{index}"
        select_options.append(
            {
                "label": label[:100],
                "value": value,
                "description": description[:100],
                "emoji": {"name": "🤖"},
            }
        )
        select_args[value] = ["copilot", "find", stage]
    custom_id = f"{maa_copilot.CARD_BUTTON_PREFIX}stage-select"
    rows = [
        {
            "type": 1,
            "components": [
                {
                    "type": 3,
                    "custom_id": custom_id,
                    "placeholder": "🤖 选一关，选中即开始搜作业",
                    "min_values": 1,
                    "max_values": 1,
                    "options": select_options,
                }
            ],
        }
    ]
    entries = {
        custom_id: {
            "kind": "exec",
            "script": "maa_action.py",
            "select_args": select_args,
        }
    }
    return rows, entries


def copilot_card() -> tuple[bool, str]:
    """发一张「现在能抄的关」卡（D6 的卡片部分）。

    只读本地数据、一次 Discord POST，因此可以在动作脚本里同步做完，
    不必派 worker（不变量 #6 的 20s 预算够）。
    """
    from maa_plan_card import copilot_card_view

    config = load_config()
    channel_id = str(config.get("channel_id", "")).strip()
    if not channel_id.isdigit():
        return False, "config.json 中尚未配置 Discord channel_id。"
    embed, options = copilot_card_view(config)
    rows, entries = _copilot_card_components(options)

    maa_copilot.ensure_private_dirs()
    previous = load_json(maa_copilot.CARD_PATH, {})
    warning = ""
    # 先收旧卡：组件 PATCH 空 → 删旧登记 → 再写新登记。反过来做会出现
    # 「旧卡还挂着按钮、登记已经指向新卡」的一段窗口。
    try:
        retire_discord_components(
            config, previous.get("message_id") if isinstance(previous, dict) else None
        )
    except Exception as exc:  # noqa: BLE001 — (c) 收上一张卡的按钮尽力而为，失败只附在回执里
        warning = f"；上一张卡的按钮收起失败：{type(exc).__name__}: {exc}"
    with state_lock():
        registry = load_json(BUTTONS_PATH, {})
        if not isinstance(registry, dict):
            raise RuntimeError("共享按钮登记表格式错误")
        for custom_id in [
            key
            for key in registry
            if key.startswith(maa_copilot.CARD_BUTTON_PREFIX)
        ]:
            registry.pop(custom_id)
        registry.update(entries)
        atomic_write_json(BUTTONS_PATH, registry)

    message = discord_request(
        discord_token(),
        "POST",
        f"/channels/{channel_id}/messages",
        {
            "embeds": [embed],
            "components": rows,
            "allowed_mentions": {"parse": []},
        },
    )
    atomic_write_json(
        maa_copilot.CARD_PATH,
        {
            "message_id": str(message.get("id", "")) if isinstance(message, dict) else "",
            "posted_at": now_beijing().isoformat(),
        },
    )
    if not options:
        return True, f"🤖 抄作业卡已发；当前没有支持自动前往的关可抄{warning}。"
    return True, f"🤖 抄作业卡已发，共 {len(options)} 关可选{warning}。"


# ---------------------------------------------------------------------------
# 场次时间与 cron（K6）—— 只给 Wado's MAA 用，不进 Discord 登记表
# ---------------------------------------------------------------------------


def _hermes_bin(config: Config) -> str:
    return require_executable(
        config, "hermes_bin", str(Path.home() / ".local" / "bin" / "hermes"), "hermes"
    )


def _schedule_text(report: dict[str, Any]) -> str:
    lines = []
    for phase, item in report["sessions"].items():
        state = "开" if item["enabled"] else "关"
        drift = [
            f"{maa_schedule.SCRIPT_NAMES[script]} cron 是 {task['expr'] or '（找不到）'}"
            f"{'' if task['enabled'] else '（暂停）'}"
            for script, task in (item.get("cron") or {}).items()
            if not task.get("in_sync", True)
        ]
        tail = f"；与配置不一致：{'、'.join(drift)}" if drift else ""
        lines.append(f"· {PHASE_NAMES[phase]} {item['time']}（{state}）{tail}")
    if "depot_enabled" in report:
        lines.append(f"· 仓库对表 04:30（{'开' if report['depot_enabled'] else '关'}）")
    return "场次时间：\n" + "\n".join(lines)


def schedule_show() -> tuple[bool, str, dict[str, Any]]:
    report = maa_schedule.schedule_report(load_config())
    times = "，".join(
        f"{PHASE_NAMES[phase]} {item['time']}（{'开' if item['enabled'] else '关'}）"
        for phase, item in report["sessions"].items()
    )
    return done("schedule", f"{times}。", report, detail=_schedule_text(report))


def _schedule_write(
    phase: str, *, time_value: str | None = None, enabled: bool | None = None
) -> tuple[bool, str, dict[str, Any]]:
    if not valid_phase(phase):
        rejected = _reject_phase(phase)
        return refuse(reply_code(rejected), rejected[1], {})
    config = load_config()
    current = maa_common.session_schedule(config)
    slot = dict(current[phase])
    if time_value is not None:
        slot["time"] = time_value
    if enabled is not None:
        slot["enabled"] = enabled
    try:
        updated = maa_common.validate_session_schedule({**current, phase: slot})
    except ValueError as exc:
        return refuse("bad_value", str(exc), {})
    if updated == current and config.get("session_schedule") == updated:
        changed_config = config
    else:
        changed_config = maa_common.update_config({"session_schedule": updated}, action_source())
    label = maa_common.session_label(changed_config, phase)
    try:
        maa_schedule.sync_phase(changed_config, phase, toggle=enabled is not None)
    except (RuntimeError, OSError, subprocess.TimeoutExpired) as exc:
        report = maa_schedule.schedule_report(changed_config)
        return refuse(
            "schedule_not_synced",
            f"{label}已保存，但到点自动开始没跟着改好，请稍后再改一次。",
            report,
            detail=str(exc),
        )
    report = maa_schedule.schedule_report(changed_config)
    state = "开" if updated[phase]["enabled"] else "关"
    return done("schedule_saved", f"{label}已保存，到点自动开始：{state}。", report)


def schedule_set(phase: str, value: str) -> tuple[bool, str, dict[str, Any]]:
    return _schedule_write(phase, time_value=value)


def schedule_depot(enabled: bool) -> tuple[bool, str, dict[str, Any]]:
    maa_schedule.set_depot_enabled(enabled)
    report = maa_schedule.schedule_report(load_config())
    state = "开" if enabled else "关"
    return done("schedule_saved", f"仓库对表已设为：{state}。", report)


def schedule_toggle(phase: str, enabled: bool) -> tuple[bool, str, dict[str, Any]]:
    if phase == "depot":
        return schedule_depot(enabled)
    return _schedule_write(phase, enabled=enabled)


def schedule_sync() -> tuple[bool, str, dict[str, Any]]:
    """通知内置调度器按配置重载。"""
    config = load_config()
    notes: list[str] = []
    for phase in PLAN_PHASES:
        notes.extend(maa_schedule.sync_phase(config, phase))
    report = maa_schedule.schedule_report(config)
    if notes:
        return done("schedule_synced", "到点自动开始的时间已对齐。", report, detail="；".join(notes))
    return done("schedule_synced", "时间本来就一致。", report)


# ---------------------------------------------------------------------------
# 上游更新（K17–K20）—— 只给 Wado's MAA 用；更新逻辑本身只在 maa_upstream
# ---------------------------------------------------------------------------


def upstream_status(online: bool = False) -> tuple[bool, str, dict[str, Any]]:
    """离线 < 2 秒；`--online` 再查 brew / MaaResource 远端，带代理 < 20 秒。"""
    data = maa_upstream.status(load_config(), online=online)
    message = {
        "running": "游戏资源正在更新。",
        "blocked": "游戏资源现在不能用，需要先更新。",
        "stale": "游戏资源今天还没更新。",
    }.get(str(data.get("verdict") or ""), "游戏资源今天已更新。")
    return done("resource_status", message, data, detail=maa_upstream.status_text(data))


def upstream_update() -> tuple[bool, str, dict[str, Any]]:
    """过闸门后派一个脱离会话的 worker 立即返回；GUI 每 2 秒轮询 `upstream status`。"""
    config = load_config()
    reason = maa_upstream.update_gate(config)
    if not reason:
        holder = run_lock_holder()
        if holder is not None or is_run_locked():
            reason = f"{lock_holder_text(holder) or '另一个任务'}正在用游戏，等它结束再更新"
    if reason:
        return refuse("update_blocked", f"⛔ 没有开始更新：{reason}", {"started": False, "blocked": reason})
    worker = SCRIPTS_DIR / "maa_upstream.py"
    if not worker.is_file():
        return refuse(
            "not_installed", "还没装好，暂时不能更新。", {"started": False, "blocked": "未部署"},
            detail=f"{worker} 不存在",
        )
    subprocess.Popen(
        [sys.executable, str(worker), "update", "gui"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
        close_fds=True,
    )
    return done("update_started", "⏳ 开始更新游戏资源，要几分钟，期间不能开始日常。", {"started": True})


# ---------------------------------------------------------------------------
# 抄作业预览（K13）—— 只给 Wado's MAA 用：先搜、给人看全部候选，点「确认开打」才派发
# ---------------------------------------------------------------------------

PREVIEW_CANDIDATE_LIMIT = 60


def _preview_path(token: str) -> Path:
    return maa_copilot.PREVIEWS_DIR / f"{token}.json"


def _prune_previews(now: datetime) -> None:
    for path in maa_copilot.PREVIEWS_DIR.glob("*.json"):
        state = load_json(path, {})
        try:
            expires = datetime.fromisoformat(str(state.get("expires_at")))
        except (AttributeError, TypeError, ValueError):
            expires = now - timedelta(seconds=1)
        if now > expires:
            path.unlink(missing_ok=True)


def copilot_preview(stage: str) -> tuple[bool, str, dict[str, Any]]:
    """`copilot preview <关>`：只搜不派发，返回全部候选（是否完全满足、缺什么）和一个 token。

    搜索要 5～20 秒，**只给 GUI 用**，不进 Discord 的 20 秒回执路径（不变量 #6）。森空岛刷新
    失败照旧直接报错，不降级（不变量 #18）；只有完全满足的作业能被选（`maa_copilot.is_perfect`）。
    """
    from maa_copilot_worker import _stage_cost  # 理智查表只有一份实现（不变量 #45）

    config = load_config()
    from maa_plan_card import current_activity_key  # 和抄作业卡认同一期活动

    activity_key = current_activity_key(config)
    prefix = maa_copilot._activity_prefix(activity_key)
    targets, refusal, _ = _expand_copilot_targets([stage], config, prefix, activity_key)
    if refusal.startswith("导航不到"):
        # 原因（缺哪份导航定义）是给排障看的；玩家只需要知道这关自动去不了。
        return refuse("cannot_reach", "这一关暂不支持自动前往，没法抄作业。", {}, detail=refusal)
    if refusal:
        return refuse("bad_stage", refusal, {})
    if len(targets) != 1:
        return refuse("not_one_stage", "预览一次只看一关，请选具体的关卡而不是区域。", {})
    target = targets[0]
    code, stage_id = target["stage"], target["stage_id"]
    now = now_beijing()
    maa_copilot.ensure_private_dirs()
    with maa_copilot.SEARCH_LOCK_PATH.open("a+", encoding="utf-8") as lock_file:
        try:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return refuse("search_busy", "已有另一项作业正在匹配，请稍后再试。", {})
        import maa_skland

        try:
            maa_skland.refresh_roster()
        except Exception as exc:  # noqa: BLE001 — (a) 转译：任何失败都包成回执，不降级
            return refuse(
                "roster_failed",
                "森空岛的练度和理智没读到，这次不预览；稍后再试，还不行就检查森空岛的绑定。",
                {},
                detail=f"{type(exc).__name__}: {exc}",
            )
        roster = maa_copilot.load_roster()
        candidates = maa_copilot.search_copilots(
            stage_id, code, config, roster, limit=1000, use_cache=False
        )
        cost = _stage_cost(stage_id, code, config)
    shown = candidates[:PREVIEW_CANDIDATE_LIMIT]
    perfect = [int(c["id"]) for c in candidates if maa_copilot.is_perfect(c)]
    best = perfect[0] if perfect else None
    token = _new_search_token()
    blocker = dispatch_blocker(config, "", now_beijing())
    state = {
        "token": token,
        "status": "previewed",
        "stage": code,
        "stage_id": stage_id,
        "modes": target["modes"],
        "sanity_cost": cost,
        "activity_key": activity_key if prefix and code.startswith(f"{prefix}-") else "",
        "candidates": [c for c in candidates if int(c["id"]) in perfect][:PREVIEW_CANDIDATE_LIMIT],
        "best_id": best,
        "created_at": now.isoformat(),
        "expires_at": (now + maa_copilot.PREVIEW_TTL).isoformat(),
    }
    _prune_previews(now)
    atomic_write_json(_preview_path(token), state)
    os.chmod(_preview_path(token), 0o600)
    data = {
        "token": token,
        "stage": code,
        "modes": target["modes"],
        "sanity_cost": cost,
        "best_id": best,
        "blocker": blocker,
        "expires_at": state["expires_at"],
        "total": len(candidates),
        "candidates": [
            {**{k: c.get(k) for k in ("id", "title", "uploader", "ratio", "gaps", "soft_gaps",
                                      "views", "rating_ratio", "minimum_required")},
             "perfect": maa_copilot.is_perfect(c)}
            for c in shown
        ],
    }
    if best is None:
        head = f"{code} 搜到 {len(candidates)} 份作业，没有完全满足练度的，不能开打。"
    else:
        head = f"{code} 搜到 {len(candidates)} 份作业，{len(perfect)} 份完全满足，已选中最优的一份。"
    return done("previewed", head + (f"\n现在不能开打：{blocker}" if blocker else ""), data)


def copilot_go(token: str, chosen: str = "") -> tuple[bool, str, dict[str, Any]]:
    """`copilot go <token> [作业 id]`：按预览里选中的**完全满足**的那份派发（K13）。

    过同一个闸门 `dispatch_blocker()`；被挡什么都不写。派发走手动轮的同一条路：
    发「已排程」卡（Discord 上能「取消本轮」）→ `queued` → `dispatch_batch()`。
    """
    if not maa_copilot.SEARCH_TOKEN_RE.fullmatch(token or ""):
        return refuse("preview_expired", "这次预览已失效，请重新选一次关卡。", {})
    preview = load_json(_preview_path(token), {})
    if not isinstance(preview, dict) or preview.get("status") != "previewed":
        return refuse("preview_expired", "这次预览已失效（用过了或过期），请重新预览。", {})
    now = now_beijing()
    try:
        expires = datetime.fromisoformat(str(preview.get("expires_at")))
    except (TypeError, ValueError):
        expires = now - timedelta(seconds=1)
    if now > expires:
        _preview_path(token).unlink(missing_ok=True)
        return refuse("preview_expired", "这次预览已过期，请重新预览（作业和练度都可能变了）。", {})
    pool = {int(c["id"]): c for c in preview.get("candidates") or [] if isinstance(c, dict)}
    wanted = int(chosen) if chosen.isdigit() else preview.get("best_id")
    candidate = pool.get(int(wanted)) if isinstance(wanted, int) else None
    if candidate is None or not maa_copilot.is_perfect(candidate):
        return refuse("not_perfect", "只能选完全满足练度、没有任何缺口的作业。", {})
    cost = preview.get("sanity_cost")
    if not isinstance(cost, int):
        return refuse("cost_unknown", f"{preview.get('stage')} 的理智消耗查不到，拒绝执行。", {})
    config = load_config()
    blocker = dispatch_blocker(config, "", now)
    if blocker:
        return refuse("blocked", f"现在不能开打：{blocker}。", {"blocked": blocker})
    worker = SCRIPTS_DIR / "maa_copilot_worker.py"
    if not worker.is_file():
        return refuse("not_installed", "还没装好，暂时不能开打。", {}, detail=f"{worker} 不存在")
    code = str(preview["stage"])
    entries = [
        {"stage": code, "stage_id": preview["stage_id"], "mode": mode,
         "candidate": candidate, "sanity_cost": cost}
        for mode in preview.get("modes") or ["normal"]
    ]
    search = _new_search_token()
    maa_copilot.ensure_private_dirs()
    message_id = publish_round(
        search, entries, config, title=f"🤖 已排程：{code}",
        note=f"Wado's MAA 预览后确认开打：作业 {candidate['id']}「{candidate.get('title', '')}」。",
        notify=False,
    )
    state = {
        "token": search,
        "status": "queued",
        "stage": code,
        "stage_id": preview["stage_id"],
        "modes": preview.get("modes") or ["normal"],
        "targets": [{"stage": code, "stage_id": preview["stage_id"],
                     "modes": preview.get("modes") or ["normal"]}],
        "entries": entries,
        "message_id": message_id,
        "created_at": now.isoformat(),
        "expires_at": (now + maa_copilot.SEARCH_TTL).isoformat(),
        "execution_requested_at": now.isoformat(),
        "source": action_source(),
        "activity_key": preview.get("activity_key") or "",
    }
    atomic_write_json(_search_path(search), state)
    preview["status"] = "dispatched"
    preview["search_token"] = search
    atomic_write_json(_preview_path(token), preview)
    dispatch_batch(search)
    has_discord = str(config.get("channel_id") or "").strip().isdigit()
    msg = (
        f"▶️ 开打 {code}（作业 {candidate['id']}）；Discord 上有「已排程」卡，可以在那里取消。"
        if has_discord
        else f"▶️ 开打 {code}（作业 {candidate['id']}）；可随时取消。"
    )
    return done(
        "copilot_started",
        msg,
        {"token": search, "stage": code, "candidate_id": candidate["id"]},
    )


# ---------------------------------------------------------------------------
# 抄作业手动模式（2026-12-06，docs/specs/COPILOT_MANUAL_MODE.md）
# 人把游戏停在自动战斗接受的界面，这里只解析 / 匹配作业、过手动闸门、交给 worker。
# 不导航、不开关游戏；单份作业停在关卡详情页，作业集停在能看到那些关的地图上。
# ---------------------------------------------------------------------------

MANUAL_SCREENS = {
    "single": "关卡详情页（右下角有「开始行动」）",
    "list": "能看到这些关卡名的活动地图",
}
# 匹配本期作业按区出作业集：每区最多这么多组，区的顺序即 App 切换的顺序。
MANUAL_AREAS = (("normal", "普通"), ("ex", "EX"), ("s", "S"))
MANUAL_AREA_OPTIONS = 5
# 匹配用的作业集和作业原文按期缓存（进页面不再等作业站）；练度和通关状态每次现标。
MANUAL_MATCH_CACHE_TTL = timedelta(minutes=30)
# 单关候选总上限：可用作业优先占额，不足时用练度不够 / 缺干员的作业补齐。
MANUAL_STAGE_LIMIT = 5


def _upcoming_unskipped(config: Config, minutes: int, at: datetime) -> PlanPhase | None:
    """`minutes` 分钟内要开、而且**没点「跳过」**的那一场；没有返回 None。"""
    if minutes <= 0:
        return None
    for phase, target in maa_common.upcoming_sessions(config, at):
        if (target - at).total_seconds() / 60 > minutes:
            continue
        if effective_plan(at=target, phase=phase).get("skip"):
            continue
        return phase
    return None


def manual_blackout_reason(config: Config, at: datetime | None = None) -> str | None:
    """手动模式的日常避让：同样提前 `copilot_blackout_minutes`，但当天那一场已点「跳过」就不算。"""
    minutes = max(0, int(config.get("copilot_blackout_minutes", 25)))
    phase = _upcoming_unskipped(config, minutes, at or now_beijing())
    if phase is None:
        return None
    return (
        f"{session_label(config, phase)} 就要开始了（不到 {minutes} 分钟），"
        "等日常结束后再抄，或者先跳过这一场日常。"
    )


def manual_depot_reason(at: datetime | None = None) -> str | None:
    """手动模式只在仓库对表开着时才避让 04:20–05:00。"""
    reason = depot_window_reason(at)
    return reason if reason and maa_schedule.depot_enabled() else None


def manual_dispatch_blocker(config: Config, at: datetime | None = None) -> str:
    """手动模式现在能不能开打；能返回空串。和 `dispatch_blocker()` 的区别：要求游戏**开着**。"""
    moment = at or now_beijing()
    for reason in (
        manual_blackout_reason(config, moment),
        manual_depot_reason(moment),
        maa_upstream.client_outdated_reason(config),
    ):
        if reason:
            return reason
    if is_run_locked():
        return f"{lock_holder_text(run_lock_holder()) or '另一个任务'}正在用游戏，等它结束"
    online, _detail = maa_playcover.game_is_online(config)
    if not online:
        return "明日方舟没有在运行：先打开游戏，停在要打的界面再开始"
    return ""


def _manual_roster(refresh: bool = True) -> tuple[dict[str, Any] | None, str]:
    """练度只用来标缺口：森空岛刷新失败就退回上次的快照，不挡手动模式。

    `refresh=False`：本地有快照就直接用（进页面不卡在森空岛上），没有才去刷。
    """
    import maa_skland

    if not refresh and (cached := maa_copilot.load_roster()) is not None:
        return cached, ""
    try:
        maa_skland.refresh_roster()
    except Exception:  # noqa: BLE001 — (c) 手动模式练度只标缺口，刷新失败退回上次的快照
        return maa_copilot.load_roster(), "森空岛的练度这次没刷新，缺口按上次的数据标。"
    return maa_copilot.load_roster(), ""


def _manual_context(config: Config, refresh: bool = True) -> dict[str, Any]:
    """当期活动、本机关卡索引、本期每关还差哪几场（`pending`，和抄作业一览同一把尺子）。"""
    import maa_gamedata
    from maa_plan_card import current_activity_key, gamedata_activity, stage_pending

    activity_key = current_activity_key(config)
    prefix = maa_copilot._activity_prefix(activity_key)
    index = maa_copilot.load_stage_index(config)
    roster, note = _manual_roster(refresh)
    ledger = maa_copilot.load_ledger(maa_copilot.ledger_path(activity_key)) if activity_key else None
    if not isinstance(ledger, dict) or ledger.get("activity_key") != activity_key:
        ledger = None
    codes = maa_copilot.activity_stage_codes(index, prefix)
    ruler = {"index": index, "layout": maa_gamedata.load_layout(), "prefix": prefix, "config": config,
             "ledger": ledger, "roster": roster, "skland_done": {}}
    rulings = {
        code: stage_pending(code, resolved[0], ruler)
        for code in codes if (resolved := maa_copilot.resolve_copilot_stage(code, index)) is not None
    }
    pending = {code: ruling[1] for code, ruling in rulings.items()}
    # 每关要打哪些模式：网格据此区分「无突袭的关已通」（红）和「普通、突袭都通」（白）。
    modes = {code: list(ruling[0]) for code, ruling in rulings.items()}
    return {
        "activity_key": activity_key, "prefix": prefix, "index": index, "roster": roster,
        "codes": codes, "pending": pending, "modes": modes, "notes": [note] if note else [],
        "activity": gamedata_activity(), "ledger": ledger,
    }


def _manual_mark(job: dict[str, Any], ctx: dict[str, Any]) -> dict[str, Any]:
    """给作业标上 `runs`（这次要打的难度）和 `cleared`（这关本期已经打完）。

    本期活动关：只打这份作业适配、而这关还差的难度；普通已通、突袭没打的关只剩突袭那一场。
    不是本期活动的关不知道通没通，照作业适配的难度打。
    """
    left = ctx["pending"].get(job["stage"])
    if left is None:
        job["runs"], job["cleared"] = list(job["modes"]), False
        return job
    job["runs"] = [mode for mode in job["modes"] if mode in left]
    job["cleared"] = not left
    if not job["cleared"] and not job["runs"] and not job["problem"]:
        job["problem"] = "这份作业不适配这关还没打的突袭难度"
    return job


def _manual_runnable(job: dict[str, Any]) -> bool:
    """能勾：练度完全满足、能打、这关还有没打的难度。"""
    return job["perfect"] and not job["problem"] and not job["cleared"] and bool(job["runs"])


def _manual_option(
    kind: str, key: str, title: str, jobs: list[dict[str, Any]], ctx: dict[str, Any],
    set_summary: dict[str, Any] | None = None, area: str | None = None,
) -> dict[str, Any]:
    """一个可选项：单份作业或一张作业表。默认勾上能勾的关（每关一份）。"""
    seen: set[str] = set()
    selected: list[int] = []
    for job in jobs:
        _manual_mark(job, ctx)
        if _manual_runnable(job) and job["stage"] not in seen:
            seen.add(job["stage"])
            selected.append(job["id"])
    runs_count = sum(len(job.get("runs") or []) for job in jobs if job["id"] in selected)
    return {"key": key, "kind": kind, "title": title, "set": set_summary, "area": area,
            "screen": MANUAL_SCREENS[kind], "jobs": jobs, "selected": selected, "runs_count": runs_count}


def _manual_save(
    ctx: dict[str, Any], options: list[dict[str, Any]], areas: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """把选项存成一次预览（30 分钟有效），返回给 App 的那份（不带作业原文）。"""
    now = now_beijing()
    token = _new_search_token()
    state = {
        "token": token, "status": "manual", "activity_key": ctx["activity_key"],
        "prefix": ctx["prefix"], "options": options, "created_at": now.isoformat(),
        "expires_at": (now + maa_copilot.PREVIEW_TTL).isoformat(),
    }
    maa_copilot.ensure_private_dirs()
    _prune_previews(now)
    atomic_write_json(_preview_path(token), state)
    os.chmod(_preview_path(token), 0o600)
    shown = [
        {**option, "jobs": [{k: v for k, v in job.items() if k != "candidate"} for job in option["jobs"]]}
        for option in options
    ]
    return {"token": token, "expires_at": state["expires_at"], "options": shown, "areas": areas or [],
            "notes": ctx["notes"], "blocker": manual_dispatch_blocker(load_config(), now)}


def _manual_hide_gaps(jobs: list[dict[str, Any]], ctx: dict[str, Any]) -> tuple[list[dict[str, Any]], str]:
    """练度不够的作业不展示：`(留下的作业, 全被藏掉时的拒绝原因)`；藏了几份写进 notes。

    能不能打的别的原因（关卡不认识、已下架……）照旧列出来标明，只有练度这一条直接藏。
    """
    shown = [job for job in jobs if job["perfect"] or job["problem"]]
    hidden = [job for job in jobs if not (job["perfect"] or job["problem"])]
    if not hidden:
        return shown, ""
    if ctx["roster"] is None:
        return [], "还没有练度数据（森空岛没连上过），判断不了作业能不能打。"
    if not shown:
        gaps = "；".join(dict.fromkeys(g for job in hidden for g in job["gaps"] + job["soft_gaps"]))
        return [], f"练度不够：{gaps[:200]}" if gaps else "练度不够，打不了这份作业。"
    ctx["notes"].append(f"有 {len(hidden)} 份作业练度不够，没有列出来。")
    return shown, ""


def copilot_manual_parse(code: str) -> tuple[bool, str, dict[str, Any]]:
    """`copilot manual parse <作业代码>`：取单份作业或作业集，标出每份能不能打、缺什么。"""
    parsed = maa_copilot.parse_copilot_code(code)
    if parsed is None:
        return refuse("bad_code", "这不是作业代码，请粘贴作业站上复制的神秘代码。", {})
    kind, ident = parsed
    config = load_config()
    try:
        if kind == "set":
            summary = maa_copilot.fetch_copilot_set(ident)
            items = maa_copilot.fetch_copilots_by_ids(summary["copilot_ids"])
        else:
            summary = None
            items = {ident: maa_copilot.fetch_copilot_item(ident)}
    except RuntimeError as exc:
        return refuse("fetch_failed", "作业没取到：作业可能已下架，或者现在连不上作业站。", {}, detail=str(exc))
    ctx = _manual_context(config)
    jobs = [maa_copilot.manual_job(items[i], ctx["index"], ctx["roster"], config)
            for i in (summary["copilot_ids"] if summary else [ident]) if i in items]
    if summary is not None and len(jobs) < len(summary["copilot_ids"]):
        ctx["notes"].append(f"作业集里有 {len(summary['copilot_ids']) - len(jobs)} 份作业已下架。")
    if not jobs:
        return refuse("fetch_failed", "作业集里的作业都取不到了。", {})
    jobs, why = _manual_hide_gaps(jobs, ctx)
    if why:
        return refuse("not_perfect", why, {})
    if summary is None:
        option = _manual_option("single", f"c{ident}", jobs[0]["title"], jobs, ctx)
    else:
        option = _manual_option("list", f"s{ident}", summary["name"], jobs, ctx,
                                {k: v for k, v in summary.items() if k != "copilot_ids"})
    data = _manual_save(ctx, [option])
    head = f"作业集「{summary['name']}」共 {len(jobs)} 份作业。" if summary else f"作业「{jobs[0]['title']}」。"
    return done("manual_parsed", head, data)


def _manual_set_for_area(
    summary: dict[str, Any], jobs: dict[int, dict[str, Any]], codes: list[str], todo: list[str],
) -> tuple[int, list[dict[str, Any]]] | None:
    """作业集在一个区里的样子：`(热度, 每关一份作业)`；这个区还没打完的关有一关挑不出能打的作业就是 None。

    只留练度完全满足、能打的作业；同一关有几份时挑能打的难度多、再看热度的那份。
    """
    best: dict[str, dict[str, Any]] = {}
    for cid in summary["copilot_ids"]:
        job = jobs.get(cid)
        if job is None or job["stage"] not in codes or not job["perfect"] or job["problem"]:
            continue
        rival = best.get(job["stage"])
        if rival is None or (len(job["runs"]), job["views"]) > (len(rival["runs"]), rival["views"]):
            best[job["stage"]] = job
    if not all(code in best and best[code]["runs"] for code in todo):
        return None
    return sum(best[code]["views"] for code in todo), [best[code] for code in codes if code in best]


def _manual_distinct(fits: list[tuple[Any, dict[str, Any]]]) -> list[tuple[Any, dict[str, Any]]]:
    """两组在这个区挑出来的作业一模一样（大合集套了别人的分区集）就只算一个候选，留排在前面的。"""
    seen: set[tuple[int, ...]] = set()
    distinct = []
    for found, summary in fits:
        ids = tuple(job["id"] for job in found[1])
        if ids not in seen:
            seen.add(ids)
            distinct.append((found, summary))
    return distinct


def _manual_area_picks(
    sets: list[dict[str, Any]], jobs: dict[int, dict[str, Any]], codes: list[str], todo: list[str],
    ctx: dict[str, Any], area: str,
) -> list[dict[str, Any]]:
    """一个区的候选作业集：能打完这区剩下所有关、热度最高的几组；打完的区没有候选。"""
    if not todo:
        return []
    fits = [(found, summary) for summary in sets
            if (found := _manual_set_for_area(summary, jobs, codes, todo)) is not None]
    # 热度高的在前；一样热时专门打这个区的小集子在前。
    fits.sort(key=lambda pair: (pair[0][0], -len(pair[1]["copilot_ids"])), reverse=True)
    return [
        _manual_option("list", f"s{summary['id']}-{area}", summary["name"], [dict(j) for j in found[1]], ctx,
                       {k: v for k, v in summary.items() if k != "copilot_ids"}, area)
        for found, summary in _manual_distinct(fits)[:MANUAL_AREA_OPTIONS]
    ]


def _manual_clear_state(pending: list[str], modes: list[str] | None = None) -> str:
    """关卡网格的通关状态：`full` 普通、突袭都通（白）、`normal` 普通已通（红）、`none` 普通还没过。

    没有突袭的关（SideStory 普通数字关、主线等，`modes` 里没有 `raid`）普通打完就是
    `normal`：游戏里这种关只有红标，白标是突袭通关才有的。`modes` 缺省按有突袭算（旧调用）。
    """
    if not pending:
        return "full" if "raid" in (modes if modes is not None else ["normal", "raid"]) else "normal"
    return "normal" if list(pending) == ["raid"] else "none"


def _manual_area_stages(codes: list[str], ctx: dict[str, Any]) -> list[dict[str, Any]]:
    modes_of = ctx.get("modes") or {}
    stages = []
    for code in codes:
        modes = modes_of.get(code)
        pending = ctx["pending"][code]
        stages.append({
            "stage": code, "clear_state": _manual_clear_state(pending, modes),
            "last_failed": maa_copilot.stage_last_failed(ctx.get("ledger"), code, pending),
            "pending": list(pending),
            # 这关有没有突袭要打；旧版 App 不认这个字段，按 `clear_state` 照常画。
            "raid": "raid" in (modes if modes is not None else ["normal", "raid"]),
        })
    return stages


def _manual_area_options(
    sets: list[dict[str, Any]], jobs: dict[int, dict[str, Any]], ctx: dict[str, Any],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """按区出候选：`(选项, 区)`。本期有关的区都列出（打完的区也列，只是没有候选），带关卡网格。"""
    options: list[dict[str, Any]] = []
    areas: list[dict[str, Any]] = []
    for area, title in MANUAL_AREAS:
        codes = [code for code in ctx["codes"] if maa_copilot.stage_category(code) == area and code in ctx["pending"]]
        if not codes:
            continue
        todo = [code for code in codes if ctx["pending"][code]]
        picked = _manual_area_picks(sets, jobs, codes, todo, ctx, area)
        options.extend(picked)
        areas.append({"key": area, "title": title, "done": len(codes) - len(todo), "todo": len(todo),
                      "total": len(codes), "options": [option["key"] for option in picked],
                      "stages": _manual_area_stages(codes, ctx)})
    return options, areas


def _manual_match_cache_path() -> Path:
    # 和预览放一起：`_prune_previews()` 按 `expires_at` 顺手清掉过期的缓存；文件名不是预览 token，
    # `_load_manual_preview()` 不会把它当预览读。
    return maa_copilot.PREVIEWS_DIR / "manual-match-cache.json"


def _load_manual_match_cache(activity_key: str, now: datetime) -> dict[str, Any] | None:
    """本期、没过期的匹配缓存：`{sets, items, cached_at}`；没有返回 None。"""
    cache = load_json(_manual_match_cache_path(), {})
    if not isinstance(cache, dict) or not activity_key or cache.get("activity_key") != activity_key:
        return None
    try:
        expires = datetime.fromisoformat(str(cache.get("expires_at")))
    except (TypeError, ValueError):
        return None
    sets, items = cache.get("sets"), cache.get("items")
    if now > expires or not isinstance(sets, list) or not isinstance(items, dict):
        return None
    return {"sets": sets, "cached_at": str(cache.get("cached_at") or ""),
            "items": {int(k): v for k, v in items.items() if str(k).isdigit() and isinstance(v, dict)}}


def _save_manual_match_cache(
    activity_key: str, sets: list[dict[str, Any]], items: dict[int, dict[str, Any]], now: datetime,
) -> str:
    """写匹配缓存（0600），返回缓存时间。"""
    path = maa_copilot.PREVIEWS_DIR / "manual-match-cache.json"  # 即 `_manual_match_cache_path()`
    maa_copilot.ensure_private_dirs()
    atomic_write_json(path, {
        "activity_key": activity_key, "cached_at": now.isoformat(),
        "expires_at": (now + MANUAL_MATCH_CACHE_TTL).isoformat(),
        "sets": sets, "items": {str(k): v for k, v in items.items()},
    })
    os.chmod(path, 0o600)
    return now.isoformat()


def _manual_match_sources(
    ctx: dict[str, Any], keyword: str, refresh: bool,
) -> tuple[list[dict[str, Any]], dict[int, dict[str, Any]], str]:
    """匹配用的 `(作业集, 作业原文, 缓存时间)`：全通了不去作业站；有缓存且不强刷就用缓存。连不上抛 RuntimeError。"""
    now = now_beijing()
    if not any(ctx["pending"].values()):
        return [], {}, now.isoformat()
    cached = None if refresh else _load_manual_match_cache(ctx["activity_key"], now)
    if cached is not None:
        return cached["sets"], cached["items"], cached["cached_at"]
    sets = maa_copilot.search_copilot_sets(keyword)
    items = maa_copilot.fetch_copilots_by_ids(i for s in sets for i in s["copilot_ids"])
    return sets, items, _save_manual_match_cache(ctx["activity_key"], sets, items, now)


def _manual_match_message(ctx: dict[str, Any], options: list[dict[str, Any]]) -> str:
    if not any(ctx["pending"].values()):
        return "本期活动的关都打完了。"
    if not options:
        return "还没有找到练度够用的作业集，可以点开关卡看单关的作业。"
    return f"找到 {len(options)} 组作业集。"


def copilot_manual_match(refresh: bool = False) -> tuple[bool, str, dict[str, Any]]:
    """`copilot manual match [--refresh]`：按活动名搜作业集，按区（普通 / EX / S）各挑几组能打完这区剩下关的。

    全通了、或者暂时没有能打完一个区的作业集也照常回区和关卡网格（`options` 为空），App 照样能点单关。
    不强刷时用本地练度快照和 30 分钟内的作业缓存；`--refresh` 重刷森空岛练度、重拉作业站。
    """
    config = load_config()
    ctx = _manual_context(config, refresh=refresh)
    activity = ctx["activity"]
    if activity is None or not ctx["prefix"]:
        return refuse("no_activity", "现在没有开放的活动。", {})
    try:
        sets, items, cached_at = _manual_match_sources(ctx, str(activity.get("name") or ""), refresh)
    except RuntimeError as exc:
        return refuse("fetch_failed", "现在连不上作业站，稍后再试。", {}, detail=str(exc))
    jobs = {i: _manual_mark(maa_copilot.manual_job(item, ctx["index"], ctx["roster"], config), ctx)
            for i, item in items.items()}
    options, areas = _manual_area_options(sets, jobs, ctx)
    data = _manual_save(ctx, options, areas)
    data["cached_at"] = cached_at
    return done("manual_matched", _manual_match_message(ctx, options), data)


def _manual_stage_jobs(jobs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """单关候选：最多列 `MANUAL_STAGE_LIMIT` 份，可用作业优先，不足时用练度不够 / 缺干员的补齐；坏作业不列。"""
    usable = [job for job in jobs if job["perfect"] and not job["problem"]]
    short = [job for job in jobs if not job["perfect"] and not job["problem"]]
    usable.sort(key=lambda job: (bool(job["runs"]), job["views"]), reverse=True)
    short.sort(key=lambda job: (job["candidate"].get("ratio") or 0.0, job["views"]), reverse=True)
    return (usable + short)[:MANUAL_STAGE_LIMIT]


def copilot_manual_stage(stage: str) -> tuple[bool, str, dict[str, Any]]:
    """`copilot manual stage <关>`：一关的候选作业，存成预览（选项 `s0`），开打走 `copilot manual start`。"""
    config = load_config()
    ctx = _manual_context(config, refresh=False)
    resolved = maa_copilot.resolve_copilot_stage(stage, ctx["index"])
    if resolved is None:
        return refuse("unknown_stage", f"找不到关卡 {stage}。", {})
    stage_id, code = resolved
    try:
        items = maa_copilot.fetch_stage_copilots(stage_id, code, config)
    except RuntimeError as exc:
        return refuse("fetch_failed", "现在连不上作业站，稍后再试。", {}, detail=str(exc))
    jobs = _manual_stage_jobs([
        _manual_mark(maa_copilot.manual_job(item, ctx["index"], ctx["roster"], config), ctx) for item in items
    ])
    option = _manual_option("list", "s0", code, jobs, ctx)  # 同一关每关只勾一份：默认勾排在最前的能打的那份
    saved = _manual_save(ctx, [option])
    head = f"{code} 有 {len(jobs)} 份作业。" if jobs else f"{code} 还没有能用的作业。"
    return done("manual_stage", head, {**saved, "stage": code, "option": "s0", "jobs": saved["options"][0]["jobs"]})


def _manual_entries(option: dict[str, Any], jobs: list[dict[str, Any]], activity_key: str, prefix: str) -> list[dict[str, Any]]:
    """要打的条目。作业集按作业顺序，打这关还差的难度（普通在前、突袭在后）；单份作业只打详情页当前的难度。"""
    entries: list[dict[str, Any]] = []
    for job in jobs:
        if option["kind"] == "single":
            modes = ["raid"] if job["modes"] == ["raid"] else ["normal"]
        else:
            modes = list(job.get("runs", job["modes"]))
        in_activity = bool(prefix) and str(job["stage"]).startswith(f"{prefix}-")
        for mode in modes:
            entries.append({
                "stage": job["stage"], "stage_id": job["stage_id"], "mode": mode,
                "candidate": job["candidate"], "activity_key": activity_key if in_activity else "",
            })
    return entries


def _load_manual_preview(token: str) -> dict[str, Any] | None:
    if not maa_copilot.SEARCH_TOKEN_RE.fullmatch(token or ""):
        return None
    preview = load_json(_preview_path(token), {})
    if not isinstance(preview, dict) or preview.get("status") != "manual":
        return None
    try:
        expires = datetime.fromisoformat(str(preview.get("expires_at")))
    except (TypeError, ValueError):
        return None
    return preview if now_beijing() <= expires else None


def _manual_wanted(option: dict[str, Any], chosen: tuple[str, ...]) -> list[int] | None:
    """勾选的作业编号（没传就用默认勾选）；有不是数字的返回 None。"""
    if not chosen:
        return list(dict.fromkeys(option["selected"]))
    if not all(c.isdigit() for c in chosen):
        return None
    return list(dict.fromkeys(int(c) for c in chosen))


def _manual_job_refusal(job: dict[str, Any]) -> str:
    """勾上的这份作业为什么不能开打；能打返回空串。练度不够、本期打完的关和 App 一样不让勾。"""
    if job["problem"]:
        return f"{job['stage'] or job['id']} 不能打：{job['problem']}"
    if not job["perfect"]:
        return f"{job['stage']} 不能打：练度不够。"
    if job.get("cleared"):
        return f"{job['stage']} 本期已经打完了。"
    return ""


def _manual_pick(option: dict[str, Any], chosen: tuple[str, ...]) -> tuple[list[dict[str, Any]], str]:
    """按勾选挑作业；不合规返回 `([], 原因)`。"""
    wanted = _manual_wanted(option, chosen)
    if wanted is None:
        return [], "勾选的作业编号不对。"
    by_id = {int(job["id"]): job for job in option["jobs"]}
    jobs = [by_id[i] for i in wanted if i in by_id]
    if not jobs or len(jobs) != len(wanted):
        return [], "没有勾选要打的作业。"
    why = next((reason for job in jobs if (reason := _manual_job_refusal(job))), "")
    if why:
        return [], why
    if option["kind"] == "single" and len(jobs) != 1:
        return [], "单份作业一次只打一份。"
    return jobs, ""


def _manual_start_message(config: Config, option: dict[str, Any], jobs: list[dict[str, Any]], now: datetime) -> str:
    stages = "、".join(dict.fromkeys(j["stage"] for j in jobs))
    notes = [f"▶️ 开打 {stages}，先别动游戏。"]
    lead = int(config.get("auto_copilot_min_lead_minutes", DEFAULT_MIN_LEAD_MINUTES))
    soon = _upcoming_unskipped(config, lead, now)
    if soon is not None:
        notes.append(f"{session_label(config, soon)} 快到了，打不完会和日常撞上。")
    if option["kind"] == "single" and jobs[0]["modes"] == ["normal", "raid"]:
        notes.append("这份作业也适配突袭，打完切到突袭难度的详情页再开一次。")
    return "".join(notes)


def copilot_manual_start(token: str, key: str, *chosen: str) -> tuple[bool, str, dict[str, Any]]:
    """`copilot manual start <预览> <选项> [作业 id…]`：过手动闸门，交给 worker 打。"""
    preview = _load_manual_preview(token)
    if preview is None:
        return refuse("preview_expired", "这次的作业已经过期，请重新粘贴或匹配一次。", {})
    option = next((o for o in preview.get("options", []) if o.get("key") == key), None)
    if option is None:
        return refuse("bad_option", "没找到选中的作业，请重新选一次。", {})
    jobs, why = _manual_pick(option, chosen)
    if why:
        return refuse("bad_selection", why, {})
    config = load_config()
    blocker = manual_dispatch_blocker(config)
    if blocker:
        return refuse("blocked", f"现在不能开打：{blocker}。", {"blocked": blocker})
    entries = _manual_entries(option, jobs, str(preview.get("activity_key") or ""), str(preview.get("prefix") or ""))
    now = now_beijing()
    search = _new_search_token()
    state = {
        "token": search, "status": "queued", "manual": True, "manual_kind": option["kind"],
        "screen": option["screen"], "stage": entries[0]["stage"], "entries": entries,
        "targets": [{"stage": j["stage"], "stage_id": j["stage_id"],
                     "modes": [e["mode"] for e in entries if e["stage"] == j["stage"]]} for j in jobs],
        "created_at": now.isoformat(), "expires_at": (now + maa_copilot.SEARCH_TTL).isoformat(),
        "execution_requested_at": now.isoformat(), "source": action_source(), "activity_key": "",
    }
    atomic_write_json(_search_path(search), state)
    dispatch_batch(search)
    return done("copilot_started", _manual_start_message(config, option, jobs, now),
                {"token": search, "stages": list(dict.fromkeys(j["stage"] for j in jobs))})


# ---------------------------------------------------------------------------
# 配置与持久默认值（K3 / K5）—— 只给 Wado's MAA 用
# ---------------------------------------------------------------------------


def config_get() -> tuple[bool, str, dict[str, Any]]:
    data = maa_settings.snapshot(load_config())
    return done("config", f"可改的设置共 {len(data['fields'])} 项。", data)


def config_patch(raw: str) -> tuple[bool, str, dict[str, Any]]:
    """`config patch <JSON 对象>`：一次改多项，全部合规才写。"""
    try:
        updates = json.loads(raw)
    except json.JSONDecodeError as exc:
        return refuse("bad_value", "填的值格式不对。", {}, detail=f"JSON：{exc.msg}")
    if not isinstance(updates, dict):
        return refuse("bad_value", "填的值格式不对。", {}, detail="要传一个 JSON 对象：{键: 值}")
    try:
        clean = maa_settings.validate_many(updates)
    except ValueError as exc:
        return refuse("bad_value", str(exc), {})
    config = maa_common.update_config(clean, action_source())
    labels = "、".join(maa_settings.BY_KEY[key].label for key in clean)
    return done(
        "config_saved", f"已保存：{labels}。下一次日常生效，正在进行的不受影响。", maa_settings.snapshot(config)
    )


def config_set(key: str, raw: str) -> tuple[bool, str, dict[str, Any]]:
    """`config set <键> <JSON 值>`。"""
    try:
        value = json.loads(raw)
    except json.JSONDecodeError as exc:
        return refuse("bad_value", "填的值格式不对。", {}, detail=f"JSON：{exc.msg}")
    return config_patch(json.dumps({key: value}, ensure_ascii=False))


def _defaults_snapshot() -> dict[str, Any]:
    raw = load_json(DEFAULTS_PATH, {})
    plan = normalize_plan(raw if isinstance(raw, dict) else {})
    meta = raw if isinstance(raw, dict) else {}
    return {
        "stage": plan.get("stage", ""),
        "tasks": plan.get("tasks", {}),
        "source": str(meta.get("source") or ""),
        "updated_at": str(meta.get("updated_at") or ""),
    }


def defaults_show() -> tuple[bool, str, dict[str, Any]]:
    data = _defaults_snapshot()
    return done("defaults", f"默认：刷 {data['stage'] or '上次的本'}。", data)


def defaults_set(field: str, *values: str) -> tuple[bool, str, dict[str, Any]]:
    """`defaults set stage <关卡>` / `defaults set task <fight|infrast|recruit|mall|award> <on|off>`。

    `defaults.json` 是每天都生效的底子（今天的覆盖在 `plan.json`）。药和碎石不在这里：
    `normalize_plan()` 每次都强制 expiring / 0（不变量 #1 / #2）。
    """
    config = load_config()
    raw = load_json(DEFAULTS_PATH, {})
    current: dict[str, Any] = dict(normalize_plan(raw if isinstance(raw, dict) else {}))
    if field == "stage" and len(values) == 1:
        stage = values[0]
        if not valid_stage(stage, config):
            return refuse("bad_stage", f"关卡格式不对：{stage[:20]!r}", {})
        current["stage"] = stage
        what = f"默认关改成 {stage or '上次的本'}"
    elif (
        field == "task"
        and len(values) == 2
        and values[0] in maa_common.DEFAULT_TASKS
        and values[1] in ("on", "off")
    ):
        tasks: dict[str, bool] = dict(current.get("tasks") or {})
        tasks[values[0]] = values[1] == "on"
        current["tasks"] = tasks
        what = f"默认{TASK_NAMES.get(values[0], values[0])}{'开' if values[1] == 'on' else '关'}"
    else:
        return refuse("bad_args", "只能改默认关卡或默认要做的事。", {}, detail=(
            "只支持 defaults set stage <关卡> 或 "
            "defaults set task <fight|infrast|recruit|mall|award> <on|off>。"
        ))
    now = now_beijing()
    with state_lock():
        written = dict(normalize_plan(current))
        written.pop("skip", None)
        written.update({"source": action_source(), "updated_at": now.isoformat()})
        atomic_write_json(DEFAULTS_PATH, written)
    return done("defaults_saved", f"{what}；今天没单独改过的日常从下一次起生效。", _defaults_snapshot())


TASK_NAMES = {"fight": "刷理智", "infrast": "基建", "recruit": "公招", "mall": "信用商店", "award": "领奖"}


def copilot_auto(value: str) -> tuple[bool, str]:
    """`copilot auto off|on|status`：暂停 / 恢复 watcher 的自动作业。

    暂停时顺手作废还没开打的那一轮；已经在打的一轮**不中断当前这一关**
    （打到一半掐掉会白花理智），worker 每关开打前看开关，下一关就停。
    手动 `copilot find` 不受影响。
    """
    value = value.strip().lower()
    if value == "status":
        paused = maa_copilot.auto_pause_state()
        if paused:
            return True, f"⏸️ 自动作业已暂停（{str(paused.get('paused_at') or '')[:16]} 起）。"
        return True, "▶️ 自动作业运行中。"
    if value not in {"on", "off"}:
        return False, "用法：copilot auto <on|off|status>"
    if value == "on":
        maa_copilot.set_auto_paused(False, by=action_source())
        # 「今天开打前失败到上限」的停排也一并解除：用户说恢复，就是修好了。
        watch = load_json(WATCH_PATH, {})
        if isinstance(watch, dict) and watch.pop("prefight_failures", None) is not None:
            watch.pop("blocked_reason", None)
            atomic_write_json(WATCH_PATH, watch)
        return True, "▶️ 已恢复自动作业，下一次活动监控（≤15 分钟）重新排轮。"
    maa_copilot.set_auto_paused(True, by=action_source())
    watch = load_json(WATCH_PATH, {})
    token = str(watch.get("batch_token") or "") if isinstance(watch, dict) else ""
    note = ""
    if token:
        search = _load_search(token) or {}
        status = str(search.get("status") or "")
        if status in {"scheduled", "queued"}:
            changed, message_id = maa_copilot.supersede_search(token)
            if changed:
                try:
                    retire_discord_components(load_config(), message_id)
                except Exception as exc:  # noqa: BLE001 — (c) 旧卡按钮已失效，收不掉只附在回执里
                    note = f"（旧卡按钮收起失败但已失效：{type(exc).__name__}）"
                note = "已作废还没开打的一轮" + note + "。"
        elif status == "executing":
            note = "当前这一关打完就停，不会再开下一关。"
    if is_app_source(action_source()):
        return True, "⏸️ 已暂停自动作业。" + note
    return True, (
        "⏸️ 已暂停自动作业。" + note
        + "恢复：说「恢复自动作业」或 `copilot auto on`。"
    )


def copilot_stages() -> tuple[bool, str, dict[str, Any]]:
    """GUI「自动抄作业」的关卡列表：和 Discord 抄作业卡同源（`copilot_card_stages()`，K13）。只读本地。"""
    from maa_plan_card import activity_adaptation, copilot_card_stages

    config = load_config()
    stages, in_activity = copilot_card_stages(config)
    adaptation = activity_adaptation(config) if in_activity else None
    return done("copilot_stages", f"可选 {len(stages)} 关。", {
        "stages": json.loads(json.dumps(stages, ensure_ascii=False, default=str)),
        "in_activity": in_activity,
        # 当期活动里上游还没适配、所以不在列表里的关数（游戏数据认不出当期活动时是 0）。
        "unadapted": len(adaptation["unadapted"]) if adaptation else 0,
    })


def copilot_cancel(token: str) -> tuple[bool, str]:
    config = load_config()
    message_id: Any = None
    with state_lock():
        state = _load_search(token)
        if state is None:
            return refuse("not_found", "找不到这次搜索。")
        if state.get("status") not in maa_copilot.CANCELABLE_STATUSES:
            return refuse("not_cancelable", "本次作业已经失效、开始或结束，不能再取消。")
        state["status"] = "canceled"
        state["canceled_at"] = now_beijing().isoformat()
        message_id = state.get("message_id")
        atomic_write_json(_search_path(token), state)
        registry = load_json(BUTTONS_PATH, {})
        if not isinstance(registry, dict):
            raise RuntimeError("共享按钮登记表格式错误")
        maa_copilot.prune_search_buttons(token, registry)
        atomic_write_json(BUTTONS_PATH, registry)
    try:
        retire_discord_components(config, message_id)
    except Exception as exc:  # noqa: BLE001 — (c) 已取消，收按钮失败只附在回执里
        return done(
            "copilot_canceled",
            "❌ 已取消；旧卡上的按钮没收起来，但已经不能点了。",
            detail=f"收起旧卡按钮失败：{type(exc).__name__}: {exc}",
        )
    return done("copilot_canceled", "❌ 已取消，相关按钮已清理。")


# `run cancel`（不变量 #64）只停这两种：持锁种类 → 必须出现在对方命令行里的脚本名和子命令。
CANCELABLE_RUNS: dict[str, tuple[str, str]] = {
    "daily": ("maa_daily.py", ""),
    "copilot": ("maa_copilot_worker.py", "run-batch"),
}
DAILY_RUN_NAMES = {"早": "早场日常", "晚": "晚场日常", "手动": "手动日常"}


def _process_command(pid: int) -> list[str]:
    """`pid` 现在的命令行（拆成词）；进程不在或读不到返回空表。"""
    try:
        result = subprocess.run(
            ["/bin/ps", "-o", "command=", "-p", str(pid)],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    if result.returncode != 0:
        return []
    return result.stdout.strip().split()


def _is_run_process(command: list[str], script: str, subcommand: str) -> bool:
    """命令行里真有这个脚本（按文件名比，不按子串）且带着该有的子命令：防 pid 被别的程序复用。"""
    has_script = any(Path(word).name == script for word in command)
    return has_script and (not subcommand or subcommand in command)


def run_cancel(expected_run_id: str = "") -> tuple[bool, str]:
    """停下正在跑的日常 / 抄作业（REVIEW §2.2，不变量 #64）。

    读 `run.lock` 的持有者标记 → 只认 `daily` / `copilot` → 如传入 `expected_run_id`
    严格比对 `run.lock.run_id` → 核对那个 pid 的命令行真是 `maa_daily.py` /
    `maa_copilot_worker.py run-batch` → 发 SIGINT。对方自己收尾：关游戏、
    还原台前调度、发战报、`last_run.status = cancelled`、放锁。这里不等它，立即回执。
    """
    marker = run_lock_holder()
    if not marker:
        return refuse("not_running", "现在没有在跑的日常或抄作业。")
    if expected_run_id:
        current_run_id = str(marker.get("run_id") or "")
        if current_run_id != expected_run_id:
            return refuse(
                "run_changed",
                "当前运行的已经是另一场，没有停下。",
                detail=f"expected_run_id={expected_run_id} actual_run_id={current_run_id or 'none'}",
            )
    holder = str(marker.get("holder") or "")
    detail = str(marker.get("detail") or "")
    if holder not in CANCELABLE_RUNS:
        busy = lock_holder_text(marker) or "另一个任务"
        return refuse("not_cancelable", f"{busy}正在用游戏，这里停不了，等它做完。")
    name = (
        DAILY_RUN_NAMES.get(detail, "日常")
        if holder == "daily"
        else f"抄作业 {detail}".strip()
    )
    pid = marker.get("pid")
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 1:
        return refuse("unknown_run", f"认不出{name}是哪一个，没有停。", detail=f"pid={pid!r}")
    script, subcommand = CANCELABLE_RUNS[holder]
    if not _is_run_process(_process_command(pid), script, subcommand):
        return refuse("already_finished", f"{name}好像已经结束了，没有停。", detail=f"pid {pid} 不是 {script}")
    try:
        os.kill(pid, signal.SIGINT)
    except ProcessLookupError:
        return refuse("already_finished", f"{name}刚刚结束了。")
    except PermissionError:
        return refuse("no_permission", f"没有权限停下{name}。", detail=f"pid {pid}")
    return done("stopping", f"⏹️ 正在停止{name}：已经打完的不受影响，游戏会被关掉，战报稍后就到。")


def copilot_status(token: str) -> tuple[bool, str]:
    state = _load_search(token)
    if state is None:
        return False, "找不到这次搜索（可能已过期）。"
    status = str(state.get("status", ""))
    entries = state.get("entries") or []
    if status == "running":
        return True, "⏳ 还在匹配作业，稍等片刻。"
    if status == "failed":
        return True, f"❌ 未开始：{state.get('error', '未知原因')}"
    if status == "scheduled":
        when = str(state.get("scheduled_at") or "") or "条件满足后立刻开跑"
        return True, f"⏳ 已排程 {len(entries)} 项，预计 {when}。"
    if status == "queued":
        return True, "⏳ 已经排上，正在启动游戏。"
    if status == "executing":
        return True, f"▶️ 正在执行本轮 {len(entries)} 项。"
    if status == "executed":
        return True, "✅ 本轮已经执行完成，战报在频道里。"
    if status == "execution_failed":
        return True, "❌ 本轮已执行但未全部通过，不会自动重跑；战报里有逐关结果。"
    if status in {"canceled", "superseded"}:
        return True, "⛔ 这一轮已经失效。"
    return True, "⏳ 等待匹配……"


def plan_today() -> tuple[bool, str, dict[str, Any]]:
    """`plan today`：今天早场、晚场各打算做什么（只读本地，不改任何东西）。

    关是谁定的看 `stage_source`；自动定关带的上限（`farming_drops`）换成物品名，
    卡片上就能写「缺 X」。可换的关和计划卡下拉同源（`_stage_choices()`）。
    改走现成的 `plan set-stage` / `plan skip-today` / `plan fight`。
    """
    import maa_farming
    from maa_plan_card import _stage_choices

    config = load_config()
    schedule = maa_common.session_schedule(config)
    names: dict[str, str] | None = None
    sessions: list[dict[str, Any]] = []
    for phase in PLAN_PHASES:
        plan = effective_plan(phase=phase)
        override = maa_common.session_override(phase)
        drops = plan.get("farming_drops") or {}
        if drops and names is None:
            names = maa_farming.item_names(config)
        sessions.append({
            "phase": phase,
            "name": PHASE_NAMES.get(phase, phase),
            "time": str(schedule[phase]["time"]),
            "enabled": bool(schedule[phase]["enabled"]),
            "stage": str(plan.get("stage") or ""),
            "stage_source": str(plan.get("stage_source") or ""),
            "skip": bool(plan.get("skip")),
            "tasks": dict(plan.get("tasks") or {}),
            "drops": [
                {"item_id": item_id, "name": (names or {}).get(item_id, item_id), "count": count}
                for item_id, count in drops.items()
            ],
            # 手动选的关也留着当天的后备关（#71），但两个 App 只在自动定关时展示它，
            # 这里照旧只给自动定关的那一场，界面上的意思不变。
            "fallback_stage": (
                str(plan.get("farming_fallback_stage") or "")
                if plan.get("stage_source") == "auto"
                else ""
            ),
            "source": str(override.get("source") or ""),
            "updated_at": str(override.get("updated_at") or ""),
            "choices": [
                {"label": label, "stage": stage, "description": description}
                for label, stage, description in _stage_choices(plan, config)
            ],
        })
    from maa_daily import annihilation_status

    return done("plan", "今天的计划。", {
        "date": now_beijing().date().isoformat(),
        "sessions": sessions,
        "task_names": TASK_NAMES,
        # 本周剿灭合成玉进度（森空岛 + 自己打的帐）；读不到时 null。
        "annihilation": annihilation_status(),
    })


def plan_refresh_card(phase: PlanPhase) -> tuple[bool, str, dict[str, Any]]:
    from maa_plan_card import refresh_card

    return done("card_refreshed", "Discord 上的计划卡已跟着改。", {}, detail=refresh_card(phase))




def plan_auto_stage(phase: str) -> tuple[bool, str, dict[str, Any]]:
    """首页场卡选「自动选关」：马上按材料缺口算一次，写成这一场的关（`stage_source=auto`）。

    和建卡时同一套（`current_farming_result()` + `apply_auto_stage()`），只是用 `force`
    把用户手动选的关让出来。算不出来就不动原来的关。改计划不动游戏、不持锁。
    """
    if not valid_phase(phase):
        return refuse("bad_phase", f"只能改早场（am）或晚场（pm），收到 {phase[:20]!r}。", {})
    from maa_plan_card import apply_auto_stage, auto_stage, current_farming_result

    config = load_config()
    try:
        result = current_farming_result(effective_plan(phase=phase), config)
    except Exception as exc:  # noqa: BLE001 — (c) 缺口计算是旁路（森空岛 / 掉落表，失败形态不定），失败只回一句、不改计划
        return refuse(
            "auto_unavailable", "现在算不出该刷哪关，原来的关没有改，稍后再试。", {},
            detail=f"{type(exc).__name__}: {exc}",
        )
    stage, why = auto_stage(result)
    if not stage:
        return refuse("auto_unavailable", "现在定不下来自动刷哪关，原来的关没有改。", {}, detail=why)
    was_running = is_run_locked()
    apply_auto_stage(result, phase, force=True)
    if is_app_source(action_source()):
        _spawn_action(["plan", "refresh-card", phase])
    plan = effective_plan(phase=phase)
    return done("stage_auto", _confirmation(plan, was_running, phase), {"stage": stage})


def skland_refresh() -> Reply:
    """App 要一次实时理智（`POST /api/v1/sanity/refresh`）：重读森空岛，刚读过就不重复读。

    只读森空岛、不碰游戏、不持锁。
    """
    import maa_skland

    if maa_skland.load_skland_state() is None:
        return refuse("skland_unlinked", "还没绑定森空岛，读不到实时理智。", {})
    try:
        fetched, _roster = maa_skland.refresh_if_stale()
    except Exception as exc:  # noqa: BLE001 — (a) 转译：网络 / 鉴权 / 解析失败都包成回执
        return refuse(
            "skland_failed", "森空岛这次没读到理智，稍后再试。", {},
            detail=f"{type(exc).__name__}: {exc}"[:400],
        )
    if fetched:
        return done("sanity_refreshed", "理智已按森空岛更新。", {"fetched": True})
    return done("sanity_fresh", "理智刚更新过。", {"fetched": False})


def dispatch_copilot_gui(argv: list[str]) -> tuple[bool, str, dict[str, Any]] | None:
    """`dispatch_gui` 里抄作业那几条（`copilot …` 去掉第一个词）；不是这类命令返回 None。"""
    if argv == ["stages"]:
        return copilot_stages()
    if argv[:1] == ["preview"] and len(argv) == 2:
        return copilot_preview(argv[1])
    if argv[:1] == ["go"] and len(argv) in (2, 3):
        return copilot_go(argv[1], argv[2] if len(argv) == 3 else "")
    if argv[:2] == ["manual", "parse"] and len(argv) == 3:
        return copilot_manual_parse(argv[2])
    if argv[:2] == ["manual", "match"] and argv[2:] in ([], ["--refresh"]):
        return copilot_manual_match(refresh=argv[2:] == ["--refresh"])
    if argv[:2] == ["manual", "stage"] and len(argv) == 3:
        return copilot_manual_stage(argv[2])
    if argv[:2] == ["manual", "start"] and 4 <= len(argv) <= 4 + maa_copilot.MANUAL_JOB_LIMIT:
        return copilot_manual_start(argv[2], argv[3], *argv[4:])
    return None


def dispatch_gui(argv: list[str]) -> tuple[bool, str, dict[str, Any]] | None:
    """只给 Wado's MAA 用的命令：回执多带一个 `data`（结构化结果）。

    这些命令**不进 Discord 登记表**，也不在技能的命令清单里；不是这类命令返回 None。
    """
    if argv == ["config", "get"]:
        return config_get()
    if argv[:2] == ["config", "set"] and len(argv) == 4:
        return config_set(argv[2], argv[3])
    if argv[:2] == ["config", "patch"] and len(argv) == 3:
        return config_patch(argv[2])
    if argv == ["defaults", "show"]:
        return defaults_show()
    if argv[:2] == ["defaults", "set"] and len(argv) in (4, 5):
        return defaults_set(argv[2], *argv[3:])
    if argv[:2] == ["plan", "refresh-card"] and len(argv) == 3 and valid_phase(argv[2]):
        return plan_refresh_card(argv[2])
    if argv == ["plan", "today"]:
        return plan_today()
    if argv[:2] == ["plan", "auto-stage"] and len(argv) == 3:
        return plan_auto_stage(argv[2])
    if argv == ["run", "choices"]:
        return run_choices()
    if argv[:1] == ["copilot"]:
        return dispatch_copilot_gui(argv[1:])
    if argv[:2] == ["run", "local"] and 4 <= len(argv) <= 5:
        return run_local(argv[2], argv[3], *argv[4:])
    if argv == ["schedule", "show"]:
        return schedule_show()
    if argv[:2] == ["schedule", "set"] and len(argv) == 4:
        return schedule_set(argv[2], argv[3])
    if argv[:2] in (["schedule", "enable"], ["schedule", "disable"]) and len(argv) == 3:
        return schedule_toggle(argv[2], argv[1] == "enable")
    if argv[:2] == ["schedule", "depot"] and len(argv) == 3 and argv[2] in ("on", "off"):
        return schedule_depot(argv[2] == "on")
    if argv == ["schedule", "sync"]:
        return schedule_sync()
    return dispatch_sync_gui(argv)


def dispatch_sync_gui(argv: list[str]) -> tuple[bool, str, dict[str, Any]] | None:
    """`dispatch_gui` 里和外部数据对表的几条：上游资源、森空岛理智；不是这类命令返回 None。"""
    if argv in (["upstream", "status"], ["upstream", "status", "--online"]):
        return upstream_status(online=len(argv) == 3)
    if argv == ["upstream", "update"]:
        return upstream_update()
    if argv == ["skland", "refresh"]:
        return skland_refresh()
    return None


def dispatch(argv: list[str]) -> tuple[bool, str]:
    if argv[:2] == ["plan", "set-stage"] and len(argv) == 4:
        return set_stage(argv[2], argv[3])
    if argv[:2] == ["plan", "fight"] and len(argv) == 4:
        return fight_today(argv[2], argv[3])
    if argv[:2] == ["plan", "skip-today"] and len(argv) == 4:
        return skip_today(argv[2], argv[3])
    if argv == ["plan", "show"]:
        return show_plan()
    if argv == ["run", "now"]:
        return run_now()
    if argv == ["run", "cancel"]:
        return run_cancel()
    if argv[:3] == ["run", "cancel", "--run-id"] and len(argv) == 4 and argv[3].strip():
        return run_cancel(argv[3].strip())
    if argv[:2] == ["run", "start"] and len(argv) == 4:
        return run_start(argv[2], argv[3])
    if argv[:2] == ["run", "expire"] and len(argv) == 3:
        return run_expire(argv[2])
    if (
        argv[:2] == ["run", "expire"]
        and len(argv) == 5
        and argv[3] == "--after"
        and argv[4].isdigit()
    ):
        return run_expire(argv[2], int(argv[4]))
    if argv[:2] == ["run", "recommend"] and len(argv) == 3:
        return run_recommend(argv[2])
    if argv == ["log", "tail"]:
        return log_tail()
    if argv == ["copilot", "card"]:
        return copilot_card()
    if argv[:2] == ["copilot", "find"] and 3 <= len(argv) <= 2 + MAX_FIND_ARGS:
        return copilot_find(*argv[2:])
    if argv[:2] == ["copilot", "cancel"] and len(argv) == 3:
        return copilot_cancel(argv[2])
    if argv[:2] == ["copilot", "status"] and len(argv) == 3:
        return copilot_status(argv[2])
    if argv[:2] == ["copilot", "mark-cleared"] and len(argv) in (3, 4):
        return copilot_mark_cleared(argv[2], argv[3] if len(argv) == 4 else "")
    if argv[:2] == ["copilot", "unmark"] and len(argv) == 3:
        return copilot_unmark(argv[2])
    if argv[:2] == ["copilot", "auto"] and len(argv) == 3:
        return copilot_auto(argv[2])
    return refuse("unknown_command", (
        "不支持的动作；只允许 plan set-stage <关卡> <am|pm>、"
        "plan skip-today <on|off> <am|pm>、plan fight <on|off> <am|pm>、plan show、run now、run cancel、run start <关卡> <token>、"
        "run expire <token> [--after 秒]、run recommend <token>、log tail、"
        "copilot card/find/cancel/status/mark-cleared/unmark、copilot auto <on|off|status>。"
    ))


def main(argv: list[str]) -> int:
    try:
        gui = dispatch_gui(argv[1:])
        if gui is not None:
            ok, message, data = gui
            reply: tuple[Any, ...] = gui
        else:
            reply = dispatch(argv[1:])
            (ok, message), data = reply, None
    except Exception as exc:  # noqa: BLE001 — (a) 进程顶层：任何失败都要变成 ok=false 回执交给技能
        emit(False, "操作没有完成，请稍后再试。", code="error", detail=f"{type(exc).__name__}: {exc}")
        return 1
    emit(ok, message, data, code=reply_code(reply), detail=reply_detail(reply))
    return 0 if ok else 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
