#!/usr/bin/env python3
"""Wado's MAA 独立内置调度器与守护进程骨架（Phase 1 S1-5）。

职责（Phase 1）：
1. 6 条内置调度任务（全程 `Asia/Shanghai` 北京时间，零 UTC 换算）：
   - `plan_card_am`（`am.time - 10m`）
   - `daily_am`（`am.time`）
   - `plan_card_pm`（`pm.time - 10m`）
   - `daily_pm`（`pm.time`）
   - `depot`（`04:30`，受 `daemon/daemon.json` 的 `depot_enabled` 控制，默认 `false`）
   - `activity_watch`（每 15 分钟 `:00/:15/:30/:45`）
2. 同日 2 小时补跑硬规则：
   - 错过一次性日槽位时，必须同时满足：① 距计划时刻 ≤ 2 小时；② 同一北京自然日；
     ③ 未进入其他开启场次的 `manual_run_blackout_minutes` 保护窗；
   - 同场 `plan_card_*` 与 `daily_*` 均待补跑时严格串行（先 `plan_card_*` 后 `daily_*`）；
   - 超时/跨日/挤窗记 `missed`；`activity_watch` 只跑当前槽位，不补历史槽位；
   - 同一北京日已派发过、且不是 `missed` 的一次性槽位不再派发（改了场次时间也不重跑）。
3. 进程隔离与超时语义：
   - 子进程一律 `start_new_session=True`，重启守护进程绝不杀运行中业务进程；
   - 防重入以 `run.lock` / `activity_watch.lock` 为准；
   - 3600s（1 小时）硬超时仅适用于日常场（`daily_am` / `daily_pm` / `now`），绝不用于抄作业；
   - 日常超时先只给 `maa_daily` 发 `SIGINT` 触发 #64 `interrupt_once()` 优雅收尾（它自己收掉 maa-cli），
     宽限 90s 后才对整个进程组 `SIGKILL`（`maa_daily` 是组长，maa-cli 在同组，不能留下它继续动游戏）。
4. 响应 `SIGHUP` 与 `daemon/reload.flag` 热重载配置与调度表。
5. 每个开着的定时场在 `runs/index.jsonl` 有且只有一行（不变量 #74）：没开跑的由这里补记
   （错过 / 一直等锁 / 一直等计划卡 / 过了当天才发现 / 进程退出却没留行），写前按「日期 + 场次」查重。
"""

from __future__ import annotations

import fcntl
import json
import os
import signal
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from datetime import date, datetime, time as dtime, timedelta
from pathlib import Path
from typing import Any, Callable, Mapping

import maa_api
import maa_ios_resign
import maa_tls
from maa_common import (
    BEIJING,
    DAEMON_DIR,
    DEFAULT_MANUAL_RUN_BLACKOUT_MINUTES,
    PLAN_CARD_LEAD_MINUTES,
    RUN_LOCK_PATH,
    RUNS_DIR,
    SCRIPTS_DIR,
    STATE_DIR,
    append_run_index,
    atomic_write_json,
    atomic_write_text,
    ensure_private_dir,
    has_session_row,
    is_run_locked,
    load_config,
    load_json,
    lock_holder_text,
    now_beijing,
    plan_card_status,
    read_run_index,
    run_lock_holder,
    session_schedule,
    unstarted_run_row,
)

SCHEDULER_STATE_PATH = DAEMON_DIR / "scheduler.json"
DAEMON_CONFIG_PATH = DAEMON_DIR / "daemon.json"
DAEMON_PID_PATH = DAEMON_DIR / "daemon.pid"
ACTIVE_TLS_PATH = DAEMON_DIR / "active_tls.json"
RELOAD_FLAG_PATH = DAEMON_DIR / "reload.flag"
WATCH_LOCK_PATH = STATE_DIR / "activity_watch.lock"

SCHEDULER_SCHEMA_VERSION = 1
CATCHUP_WINDOW = timedelta(hours=2)
DEPOT_TIME = (4, 30)
ACTIVITY_WATCH_INTERVAL_MINUTES = 15

# 硬超时仅适用于日常场（daily_am / daily_pm / now），绝不用于抄作业 worker。
DAILY_HARD_TIMEOUT_SECONDS = 3600
DAILY_TIMEOUT_GRACE_SECONDS = 90
DAILY_TIMEOUT_JOBS = frozenset({"daily_am", "daily_pm", "now"})
RUN_LOCKED_JOBS = frozenset({"plan_card_am", "daily_am", "plan_card_pm", "daily_pm", "depot"})

JOB_ORDER = (
    "plan_card_am",
    "daily_am",
    "plan_card_pm",
    "daily_pm",
    "depot",
    "activity_watch",
)
ONE_SHOT_JOBS = JOB_ORDER[:5]
JOB_LABELS = {
    "plan_card_am": "早场计划卡",
    "daily_am": "早场日常",
    "plan_card_pm": "晚场计划卡",
    "daily_pm": "晚场日常",
    "depot": "仓库对表",
    "activity_watch": "活动监控",
}
# 定时场（早晚场日常）→ 场次；每场在场次索引里有且只有一行（不变量 #74）。
SESSION_JOBS = {"daily_am": "am", "daily_pm": "pm"}
PLAN_CARD_OF = {"daily_am": "plan_card_am", "daily_pm": "plan_card_pm"}
# 过了当天才发现的错过最多往回补记几天。
BACKFILL_DAYS = 7
# 两拍之间隔了这么久，说明这段时间守护进程没走拍（多半是机器睡眠）。
TICK_GAP = timedelta(minutes=2)
# 进程退出后认这一场的行：开始时刻不早于派发时刻减这么多。
ROW_SINCE_SLACK = timedelta(seconds=5)


def default_daemon_config() -> dict[str, Any]:
    return {
        "schema_version": 1,
        "notify_backend": "none",
        "bark_base_url": "https://api.day.app",
        "bark_icon_url": "",
        "depot_enabled": False,
        "api_enabled": True,
        "api_host": "0.0.0.0",
        "api_port": 18170,
        "lan_ip": "192.168.50.2",
        "remote_url": "https://maa.luxraykit.com",
        "allowed_cidrs": list(maa_api.DEFAULT_ALLOWED_CIDRS),
        "tls_cert_path": "",
        "tls_key_path": "",
        "tls_handshake_timeout": maa_api.DEFAULT_HANDSHAKE_TIMEOUT,
        "tls_warn_days": maa_tls.DEFAULT_WARN_DAYS,
        "sse_keepalive_seconds": maa_api.DEFAULT_SSE_KEEPALIVE_SECONDS,
        # S4-1 无线续签：没填 UDID 就不续签（开发副本保持空）。
        "ios_resign_enabled": True,
        "ios_device_udid": "",
        "ios_device_lan_ip": "",
    }


def load_daemon_config(path: Path | None = None) -> dict[str, Any]:
    target = path or DAEMON_CONFIG_PATH
    raw = load_json(target, {})
    merged = default_daemon_config()
    if isinstance(raw, dict):
        merged.update(raw)
    merged["depot_enabled"] = bool(merged.get("depot_enabled", False))
    return merged


def is_watch_locked(lock_path: Path | None = None) -> bool:
    """探测 `activity_watch.lock` 是否正被占用（非阻塞）。"""
    path = lock_path or WATCH_LOCK_PATH
    if not path.exists():
        return False
    try:
        with path.open("a+", encoding="utf-8") as handle:
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            return False
    except OSError:
        return False


def _parse_hhmm(hhmm: str) -> tuple[int, int]:
    hour_s, minute_s = hhmm.split(":")
    return int(hour_s), int(minute_s)


def job_argv(job_key: str, *, scripts_dir: Path | None = None, python_bin: str | None = None) -> list[str]:
    scripts = scripts_dir or SCRIPTS_DIR
    py = python_bin or sys.executable
    mapping: dict[str, list[str]] = {
        "plan_card_am": [py, str(scripts / "maa_plan_card.py"), "am"],
        "daily_am": [py, str(scripts / "maa_daily.py"), "am"],
        "plan_card_pm": [py, str(scripts / "maa_plan_card.py"), "pm"],
        "daily_pm": [py, str(scripts / "maa_daily.py"), "pm"],
        "depot": [py, str(scripts / "maa_depot.py")],
        "activity_watch": [py, str(scripts / "maa_activity_watch.py")],
    }
    if job_key not in mapping:
        raise ValueError(f"未知调度任务：{job_key}")
    return mapping[job_key]


def today_slot_for(
    job_key: str,
    config: Mapping[str, Any],
    daemon_cfg: Mapping[str, Any],
    now: datetime,
) -> tuple[bool, datetime | None]:
    """返回 `(是否启用, 当天或当前周期的计划时刻)`（全部北京时区）。"""
    moment = now.astimezone(BEIJING)
    schedule = session_schedule(config)
    if job_key in ("plan_card_am", "daily_am"):
        slot = schedule["am"]
        enabled = bool(slot["enabled"])
        hour, minute = _parse_hhmm(str(slot["time"]))
        target = moment.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if job_key == "plan_card_am":
            target -= timedelta(minutes=PLAN_CARD_LEAD_MINUTES)
        return enabled, target
    if job_key in ("plan_card_pm", "daily_pm"):
        slot = schedule["pm"]
        enabled = bool(slot["enabled"])
        hour, minute = _parse_hhmm(str(slot["time"]))
        target = moment.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if job_key == "plan_card_pm":
            target -= timedelta(minutes=PLAN_CARD_LEAD_MINUTES)
        return enabled, target
    if job_key == "depot":
        enabled = bool(daemon_cfg.get("depot_enabled", False))
        target = moment.replace(hour=DEPOT_TIME[0], minute=DEPOT_TIME[1], second=0, microsecond=0)
        return enabled, target
    if job_key == "activity_watch":
        floored = (moment.minute // ACTIVITY_WATCH_INTERVAL_MINUTES) * ACTIVITY_WATCH_INTERVAL_MINUTES
        target = moment.replace(minute=floored, second=0, microsecond=0)
        return True, target
    raise ValueError(f"未知调度任务：{job_key}")


def dispatched_today(scheduled: datetime, last_slot: str, last_status: str) -> bool:
    """一次性日槽位当天是否已派发过：`last_slot` 落在 `scheduled` 的北京日、且不是 `missed`。

    槽位键是「日期+时分」，改了场次时间键就变；只比整键会把当天跑过的那场再跑一遍（S1）。
    `missed` 不算派发过：当天错过的那场改到更晚时间照常跑。
    """
    if not last_slot or last_status == "missed":
        return False
    return str(last_slot)[:10] == scheduled.astimezone(BEIJING).strftime("%Y-%m-%d")


def next_run_for(
    job_key: str,
    config: Mapping[str, Any],
    daemon_cfg: Mapping[str, Any],
    now: datetime,
    last_slot: str = "",
    last_status: str = "",
) -> datetime | None:
    """计算下一次计划触发时间（供 `scheduler.json` 和 `schedule show` 展示）。

    和 `tick()` 同一条规则：今天已派发过且不是 `missed` 的，下一次是明天。
    """
    moment = now.astimezone(BEIJING)
    enabled, current = today_slot_for(job_key, config, daemon_cfg, moment)
    if not enabled or current is None:
        return None
    if job_key == "activity_watch":
        current_key = current.strftime("%Y-%m-%dT%H:%M")
        if last_slot == current_key or moment > current:
            return current + timedelta(minutes=ACTIVITY_WATCH_INTERVAL_MINUTES)
        return current
    current_key = current.strftime("%Y-%m-%dT%H:%M")
    if (
        moment <= current
        and last_slot != current_key
        and not dispatched_today(current, last_slot, last_status)
    ):
        return current
    # 下一个自然日的同一槽位
    tomorrow = (moment + timedelta(days=1)).replace(hour=12, minute=0, second=0, microsecond=0)
    _en, nxt = today_slot_for(job_key, config, daemon_cfg, tomorrow)
    return nxt


def _in_other_session_blackout(job_key: str, config: Mapping[str, Any], now: datetime) -> bool:
    """是否已进入「另一场」的 `manual_run_blackout_minutes` 保护窗口。"""
    moment = now.astimezone(BEIJING)
    blackout = max(0, int(config.get("manual_run_blackout_minutes", DEFAULT_MANUAL_RUN_BLACKOUT_MINUTES)))
    if blackout <= 0:
        return False
    own_phase = "am" if job_key.endswith("_am") else "pm" if job_key.endswith("_pm") else ""
    schedule = session_schedule(config)
    for phase, slot in schedule.items():
        if phase == own_phase or not slot.get("enabled"):
            continue
        hour, minute = _parse_hhmm(str(slot["time"]))
        target = moment.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if target < moment:
            target += timedelta(days=1)
        delta_minutes = (target - moment).total_seconds() / 60.0
        if 0 <= delta_minutes <= blackout:
            return True
    return False


def evaluate_catchup(
    job_key: str,
    scheduled: datetime,
    now: datetime,
    config: Mapping[str, Any],
) -> tuple[str, str]:
    """评估已过点的一次性日槽位：返回 `("run"|"missed", 原因)`。

    三条硬规则：
    1. 距计划时刻 ≤ 2 小时；
    2. 同一北京自然日（`now.date() == scheduled.date()`）；
    3. 未进入其他开启场次的 `manual_run_blackout_minutes` 保护窗。
    """
    moment = now.astimezone(BEIJING)
    sched = scheduled.astimezone(BEIJING)
    if moment.date() != sched.date():
        return "missed", "跨北京自然日，不补跑"
    elapsed = moment - sched
    if elapsed < timedelta(0):
        return "wait", ""
    if elapsed > CATCHUP_WINDOW:
        return "missed", f"已错过超过 {int(CATCHUP_WINDOW.total_seconds() // 3600)} 小时，不补跑"
    if _in_other_session_blackout(job_key, config, moment):
        return "missed", "已进入下一场保护窗口，不补跑"
    if elapsed > timedelta(minutes=1):
        return "run", f"同日补跑（迟到 {int(elapsed.total_seconds() // 60)} 分钟）"
    return "run", "准点触发"


@dataclass
class TrackedProcess:
    job_key: str
    slot_key: str
    proc: Any
    started_at: datetime
    sigint_sent_at: datetime | None = None
    killed: bool = False


@dataclass
class SchedulerState:
    jobs: dict[str, dict[str, Any]] = field(default_factory=dict)

    @classmethod
    def load(cls, path: Path) -> SchedulerState:
        raw = load_json(path, {})
        jobs = raw.get("jobs") if isinstance(raw, dict) else {}
        return cls(jobs=dict(jobs) if isinstance(jobs, dict) else {})

    def entry(self, job_key: str) -> dict[str, Any]:
        return self.jobs.setdefault(job_key, {})

    def save(
        self,
        path: Path,
        config: Mapping[str, Any],
        daemon_cfg: Mapping[str, Any],
        now: datetime,
    ) -> None:
        out_jobs: dict[str, dict[str, Any]] = {}
        for key in JOB_ORDER:
            item = dict(self.jobs.get(key) or {})
            enabled, _cur = today_slot_for(key, config, daemon_cfg, now)
            nxt = next_run_for(
                key,
                config,
                daemon_cfg,
                now,
                str(item.get("last_slot") or ""),
                str(item.get("last_status") or ""),
            )
            item["enabled"] = enabled
            item["next_run_at"] = nxt.isoformat() if nxt is not None else None
            out_jobs[key] = item
        doc = {
            "schema_version": SCHEDULER_SCHEMA_VERSION,
            "timezone": "Asia/Shanghai",
            "updated_at": now.astimezone(BEIJING).isoformat(),
            "depot_enabled": bool(daemon_cfg.get("depot_enabled", False)),
            "jobs": out_jobs,
        }
        atomic_write_json(path, doc)


class DaemonScheduler:
    """内置调度器与子进程生命周期管理器（纯 stdlib，支持完全离线单测）。"""

    def __init__(
        self,
        *,
        state_path: Path | None = None,
        daemon_config_path: Path | None = None,
        scripts_dir: Path | None = None,
        python_bin: str | None = None,
        clock: Callable[[], datetime] = now_beijing,
        config_loader: Callable[[], Mapping[str, Any]] = load_config,
        run_lock_probe: Callable[[], bool] = is_run_locked,
        watch_lock_probe: Callable[[], bool] = is_watch_locked,
        spawner: Callable[[list[str]], Any] | None = None,
        signaler: Callable[[int, int], None] = os.kill,
        group_signaler: Callable[[int, int], None] = os.killpg,
        runs_dir: Path | None = None,
        lock_holder: Callable[[], Mapping[str, Any] | None] = run_lock_holder,
    ) -> None:
        self.runs_dir = runs_dir or RUNS_DIR
        self.lock_holder = lock_holder
        self.state_path = state_path or SCHEDULER_STATE_PATH
        self.daemon_config_path = daemon_config_path or DAEMON_CONFIG_PATH
        self.scripts_dir = scripts_dir or SCRIPTS_DIR
        self.python_bin = python_bin or sys.executable
        self.clock = clock
        self.config_loader = config_loader
        self.run_lock_probe = run_lock_probe
        self.watch_lock_probe = watch_lock_probe
        self.spawner = spawner or self._default_spawn
        self.signaler = signaler
        # 硬超时的 SIGKILL 发给整个进程组：子进程 start_new_session=True，组号就是它的 pid。
        self.group_signaler = group_signaler
        self.state = SchedulerState.load(self.state_path)
        self.active: dict[str, TrackedProcess] = {}
        # 判「错过」的原因用：本进程什么时候起来的、上一拍是什么时候（#74）。
        self.started_at = self.clock().astimezone(BEIJING)
        self.last_tick_at: datetime | None = None
        # 停机前那一场是关着的：停机期间那几天不知道开没开，一律不补记。
        yesterday = (self.started_at - timedelta(days=1)).date().isoformat()
        for job_key in SESSION_JOBS:
            entry = self.state.jobs.get(job_key)
            if isinstance(entry, dict) and entry.get("enabled") is False:
                entry["accounted_through"] = max(str(entry.get("accounted_through") or ""), yesterday)

    @staticmethod
    def _default_spawn(argv: list[str]) -> subprocess.Popen[bytes]:
        # 所有业务子进程脱离守护进程会话，确保重启守护进程不杀运行中任务（#62）。
        return subprocess.Popen(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            close_fds=True,
        )

    def _poll_active(self, now: datetime) -> bool:
        """收已退出的子进程、给超时的日常发信号；返回这一拍有没有任务退出。"""
        finished = False
        for job_key in list(self.active):
            tracked = self.active[job_key]
            code = tracked.proc.poll()
            if code is not None:
                self._finish(tracked, int(code), now)
                finished = True
                continue

            # 1 小时硬超时仅适用于日常场，绝不用于抄作业或其他任务。
            if job_key not in DAILY_TIMEOUT_JOBS:
                continue
            elapsed = (now - tracked.started_at).total_seconds()
            if tracked.sigint_sent_at is None and elapsed >= DAILY_HARD_TIMEOUT_SECONDS:
                tracked.sigint_sent_at = now
                try:
                    self.signaler(tracked.proc.pid, signal.SIGINT)
                except ProcessLookupError:
                    pass
                entry = self.state.entry(job_key)
                entry["last_status"] = "timeout_stopping"
                entry["last_detail"] = f"已达 {DAILY_HARD_TIMEOUT_SECONDS}s 上限，已发 SIGINT 优雅收尾"
            elif (
                tracked.sigint_sent_at is not None
                and not tracked.killed
                and (now - tracked.sigint_sent_at).total_seconds() >= DAILY_TIMEOUT_GRACE_SECONDS
            ):
                tracked.killed = True
                try:
                    # 杀整组：只杀 maa_daily 会留下同组的 maa-cli，在 run.lock 释放后继续动游戏（X1）。
                    self.group_signaler(tracked.proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                entry = self.state.entry(job_key)
                entry["last_status"] = "timeout_killed"
                entry["last_detail"] = f"宽限 {DAILY_TIMEOUT_GRACE_SECONDS}s 后未退出，已对整个进程组 SIGKILL"
        return finished

    def _finish(self, tracked: TrackedProcess, code: int, now: datetime) -> None:
        """子进程退出：记结果；定时场日常非零退出（或被超时停掉）时查它有没有留下索引行（#74）。"""
        job_key = tracked.job_key
        entry = self.state.entry(job_key)
        entry["last_finished_at"] = now.isoformat()
        entry["last_exit_code"] = code
        if tracked.sigint_sent_at is not None:
            entry["last_status"] = "timeout"
            entry["last_detail"] = "日常超时已停止"
        else:
            entry["last_status"] = "ok" if code == 0 else "failed"
            entry["last_detail"] = "" if code == 0 else f"退出码 {code}"
        self.active.pop(job_key, None)
        if job_key in SESSION_JOBS and (code != 0 or tracked.sigint_sent_at is not None):
            self._index_exit_without_row(tracked, code, now)

    def _is_busy_for(self, job_key: str) -> bool:
        if job_key in self.active:
            return True
        if job_key == "activity_watch":
            return self.watch_lock_probe()
        if job_key in RUN_LOCKED_JOBS:
            # 只要已有同组任务被守护进程跟踪或在外部持有 run.lock，绝不重入。
            if any(k in RUN_LOCKED_JOBS for k in self.active):
                return True
            return self.run_lock_probe()
        return False

    def _dispatch(self, job_key: str, slot_key: str, reason: str, now: datetime) -> None:
        argv = job_argv(job_key, scripts_dir=self.scripts_dir, python_bin=self.python_bin)
        proc = self.spawner(argv)
        self.active[job_key] = TrackedProcess(
            job_key=job_key,
            slot_key=slot_key,
            proc=proc,
            started_at=now,
        )
        entry = self.state.entry(job_key)
        entry["last_slot"] = slot_key
        entry["last_run_at"] = now.isoformat()
        entry["last_status"] = "running"
        entry["last_detail"] = reason
        entry["pid"] = getattr(proc, "pid", None)
        for key in ("waiting_slot", "waiting_on", "waiting_detail"):
            entry.pop(key, None)

    def tick(self) -> list[str]:
        """执行一拍调度，返回本拍新启动的任务 key 列表。"""
        now = self.clock().astimezone(BEIJING)
        config = self.config_loader()
        daemon_cfg = load_daemon_config(self.daemon_config_path)

        if self._poll_active(now):
            # 有任务刚退出：先落盘，同一拍紧接着拉起的日常读得到计划卡的结果（`plan_card`，#74）。
            self.state.save(self.state_path, config, daemon_cfg, now)
        launched: list[str] = []

        # 1. 先检查一次性日槽位（按 JOB_ORDER：确保同场 plan_card_* 严格排在 daily_* 之前）。
        pending_plan_cards: set[str] = set()
        for job_key in ONE_SHOT_JOBS:
            if self._tick_one_shot(job_key, now, config, daemon_cfg, pending_plan_cards):
                launched.append(job_key)
        # 过了当天才发现的错过（守护进程停了、机器睡过了零点）补记进场次索引（#74）。
        self._backfill_unrun_sessions(now, config, daemon_cfg)

        # 2. 周期任务 activity_watch：只跑当前 15 分钟槽位，不补历史槽位。
        enabled, watch_slot = today_slot_for("activity_watch", config, daemon_cfg, now)
        if enabled and watch_slot is not None:
            watch_key = watch_slot.strftime("%Y-%m-%dT%H:%M")
            entry = self.state.entry("activity_watch")
            if entry.get("last_slot") != watch_key and not self._is_busy_for("activity_watch"):
                self._dispatch("activity_watch", watch_key, "周期触发", now)
                launched.append("activity_watch")

        self.last_tick_at = now
        self.state.save(self.state_path, config, daemon_cfg, now)
        return launched

    def _tick_one_shot(
        self,
        job_key: str,
        now: datetime,
        config: Mapping[str, Any],
        daemon_cfg: Mapping[str, Any],
        pending_plan_cards: set[str],
    ) -> bool:
        """一次性日槽位走一拍：该派发就派发（返回 True），错过就记 `missed`，挡住就等下一拍。"""
        enabled, scheduled = today_slot_for(job_key, config, daemon_cfg, now)
        if scheduled is None:
            return False
        entry = self.state.entry(job_key)
        if not enabled:
            if job_key in SESSION_JOBS:
                # 关着的那天不算错过：之后不往回补记（#74）。
                entry["accounted_through"] = scheduled.date().isoformat()
            return False
        slot_key = scheduled.strftime("%Y-%m-%dT%H:%M")
        if entry.get("last_slot") == slot_key:
            return False
        # 改了场次时间槽位键会变：同一北京日已派发过（且不是 missed）就跳过，不派发、也不改写成 missed。
        if dispatched_today(scheduled, str(entry.get("last_slot") or ""), str(entry.get("last_status") or "")):
            return False
        if now < scheduled:
            return False
        decision, reason = evaluate_catchup(job_key, scheduled, now, config)
        if decision == "missed":
            entry.update(last_slot=slot_key, last_status="missed", last_detail=reason, missed_at=now.isoformat())
            if job_key in SESSION_JOBS:
                self._index_unrun_session(job_key, scheduled, reason, now)
            return False
        if decision != "run" or self._blocked(job_key, slot_key, pending_plan_cards):
            return False
        self._dispatch(job_key, slot_key, reason, now)
        if job_key in PLAN_CARD_OF.values():
            pending_plan_cards.add(job_key)
        return True

    def _blocked(self, job_key: str, slot_key: str, pending_plan_cards: set[str]) -> bool:
        """同场串行约束 + 防重入：被挡住就等下一拍，定时场记下在等什么（#74）。

        plan_card_* 正在跑或本拍刚待跑，daily_* 必须等待；被挡住的计划卡记进 `pending_plan_cards`。
        """
        plan_card = PLAN_CARD_OF.get(job_key, "")
        if plan_card and (plan_card in pending_plan_cards or plan_card in self.active):
            self._note_wait(job_key, slot_key, "plan_card" if plan_card in self.active else "lock_conflict")
            return True
        if not self._is_busy_for(job_key):
            return False
        if job_key in PLAN_CARD_OF.values():
            pending_plan_cards.add(job_key)
        self._note_wait(job_key, slot_key, "lock_conflict")
        return True

    # ---- 场次索引：每个定时场有且只有一行（不变量 #74）------------------------------

    def _note_wait(self, job_key: str, slot_key: str, kind: str) -> None:
        """定时场到点被挡住：记下在等什么，挡到错过时据此写 `failure`。"""
        if job_key not in SESSION_JOBS:
            return
        entry = self.state.entry(job_key)
        if kind == "plan_card":
            detail = "同场计划卡一直没跑完"
        else:
            busy = [JOB_LABELS.get(key, key) for key in self.active if key in RUN_LOCKED_JOBS]
            detail = lock_holder_text(self.lock_holder()) or "、".join(busy) or "别的任务"
        entry.update(waiting_slot=slot_key, waiting_on=kind, waiting_detail=detail)

    def _unrun_cause(
        self, entry: Mapping[str, Any], scheduled: datetime, reason: str, now: datetime
    ) -> tuple[str, str]:
        """没开跑的定时场记哪种 `failure`、给人看的原因是什么。"""
        if entry.get("waiting_slot") == scheduled.strftime("%Y-%m-%dT%H:%M"):
            detail = str(entry.get("waiting_detail") or "")
            if entry.get("waiting_on") == "plan_card":
                return "plan_card", f"{detail}，本场没有开跑；{reason}"
            return "lock_conflict", f"{detail}一直占着游戏，本场没有开跑；{reason}"
        if self.started_at > scheduled:
            return "missed", f"到点时守护进程没在运行；{reason}"
        if self.last_tick_at is not None and now - self.last_tick_at > TICK_GAP:
            return "missed", f"到点时守护进程没有走拍（机器可能在睡眠）；{reason}"
        return "missed", reason

    def _index_unrun_session(self, job_key: str, scheduled: datetime, reason: str, now: datetime) -> None:
        """一场定时场判定没开跑：索引里那天还没有这一场的行就补一行。"""
        entry = self.state.entry(job_key)
        day = scheduled.date().isoformat()
        if str(entry.get("accounted_through") or "") >= day:
            return  # 那天关着过
        phase = SESSION_JOBS[job_key]
        holder = self.lock_holder() or {}
        if str(holder.get("run_id") or "").startswith(f"{day}-{phase}-"):
            return  # 这一场正由别处（终端）跑着，它收尾时自己写
        if has_session_row(read_run_index(self.runs_dir), phase, day):
            return
        failure, detail = self._unrun_cause(entry, scheduled, reason, now)
        row = unstarted_run_row(
            phase, scheduled, failure, detail, recorded=now, plan_card=self._plan_card_on(job_key, day)
        )
        append_run_index(self.runs_dir, row)

    def _backfill_unrun_sessions(
        self, now: datetime, config: Mapping[str, Any], daemon_cfg: Mapping[str, Any]
    ) -> None:
        """前几天的定时场既没派发也没记错过（守护进程停了 / 机器睡过零点）：补记 `missed`。

        起点是 `last_slot` 和 `accounted_through` 里较晚的那天，最多回看 `BACKFILL_DAYS` 天；
        从没派发过（新装）不补；现在关着的场不补。补完把 `accounted_through` 推到昨天。
        """
        yesterday = now.date() - timedelta(days=1)
        for job_key in SESSION_JOBS:
            entry = self.state.entry(job_key)
            marks = [str(entry.get(key) or "")[:10] for key in ("last_slot", "accounted_through")]
            try:
                start = max(date.fromisoformat(mark) for mark in marks if mark)
            except ValueError:  # 都是空的（从没派发过）或认不出
                start = yesterday
            if start >= yesterday:
                continue
            first = max(start + timedelta(days=1), yesterday - timedelta(days=BACKFILL_DAYS - 1))
            for offset in range((yesterday - first).days + 1):
                noon = datetime.combine(first + timedelta(days=offset), dtime(12), tzinfo=BEIJING)
                enabled, scheduled = today_slot_for(job_key, config, daemon_cfg, noon)
                if enabled and scheduled is not None:
                    self._index_unrun_session(job_key, scheduled, "过了当天才发现，不补跑", now)
            entry["accounted_through"] = yesterday.isoformat()

    def _index_exit_without_row(self, tracked: TrackedProcess, code: int, now: datetime) -> None:
        """定时场日常非零退出（或被超时停掉）却没留下这一场的行：补一行（崩溃 / 被强杀）。"""
        phase = SESSION_JOBS[tracked.job_key]
        since = tracked.started_at - ROW_SINCE_SLACK
        if has_session_row(read_run_index(self.runs_dir), phase, tracked.started_at.date().isoformat(), since):
            return
        if tracked.sigint_sent_at is not None:
            failure = "timeout"
            detail = f"超过 {DAILY_HARD_TIMEOUT_SECONDS // 60} 分钟被守护进程停掉，退出码 {code}"
        else:
            failure, detail = "crashed", f"日常进程退出码 {code}，没留下这一场的记录"
        day = tracked.started_at.date().isoformat()
        row = unstarted_run_row(
            phase, tracked.started_at, failure, detail,
            finished=now, recorded=now, plan_card=self._plan_card_on(tracked.job_key, day),
        )
        append_run_index(self.runs_dir, row)

    def _plan_card_on(self, job_key: str, day: str) -> str | None:
        """同场计划卡在 `day` 那天的结果（写进这一场的 `plan_card`）。"""
        return plan_card_status(self.state.jobs.get(PLAN_CARD_OF[job_key]), day)

    def reload(self) -> None:
        """热重载：立即按最新配置刷新 `scheduler.json` 中的下次触发时间。"""
        now = self.clock().astimezone(BEIJING)
        config = self.config_loader()
        daemon_cfg = load_daemon_config(self.daemon_config_path)
        self.state.save(self.state_path, config, daemon_cfg, now)


class ResignMonitor:
    """S4-1：到续签窗口后每 25 分钟拉起一次 `maa_ios_resign.py auto`（子进程脱离会话，构建不卡主循环）。"""

    def __init__(
        self,
        *,
        scripts_dir: Path | None = None,
        python_bin: str | None = None,
        daemon_dir: Path | None = None,
        app_active: Callable[[], bool] = lambda: False,
        spawner: Callable[[list[str]], Any] = maa_ios_resign.default_spawn,
    ) -> None:
        self.scripts_dir = scripts_dir or SCRIPTS_DIR
        self.python_bin = python_bin or sys.executable
        self.daemon_dir = daemon_dir or DAEMON_DIR
        self.app_active = app_active
        self.spawner = spawner
        self.last_check: datetime | None = None
        self.proc: Any = None

    def tick(self, now: datetime) -> bool:
        if self.proc is not None and self.proc.poll() is None:
            return False
        self.proc = None
        if maa_ios_resign.is_locked(self.daemon_dir / "resign.lock"):
            return False
        cfg = maa_ios_resign.load_resign_config(self.daemon_dir / "daemon.json")
        state = maa_ios_resign.load_state(self.daemon_dir / "resign.json")
        if not maa_ios_resign.auto_should_spawn(state, cfg, now, self.last_check):
            return False
        self.last_check = now
        args = ["auto"] + (["--app-active"] if self.app_active() else [])
        self.proc = self.spawner(maa_ios_resign.spawn_argv(self.scripts_dir, self.python_bin, *args))
        return True


def _resolve_tls_paths(daemon_cfg: Mapping[str, Any]) -> tuple[Path, Path]:
    raw_cert = str(daemon_cfg.get("tls_cert_path") or "").strip()
    raw_key = str(daemon_cfg.get("tls_key_path") or "").strip()
    cert_path = Path(raw_cert).expanduser() if raw_cert else DAEMON_DIR / "tls" / "cert.pem"
    key_path = Path(raw_key).expanduser() if raw_key else DAEMON_DIR / "tls" / "key.pem"
    return cert_path, key_path


def _write_active_tls(info: Mapping[str, Any] | None) -> None:
    if not info:
        return
    doc = {"schema_version": 1, "pid": os.getpid(), **dict(info)}
    atomic_write_json(ACTIVE_TLS_PATH, doc)
    os.chmod(ACTIVE_TLS_PATH, 0o600)


def _clear_active_tls_if_mine() -> None:
    try:
        raw = load_json(ACTIVE_TLS_PATH, {})
        if isinstance(raw, dict) and raw.get("pid") == os.getpid():
            ACTIVE_TLS_PATH.unlink(missing_ok=True)
    except OSError:
        pass


class AsyncCertMonitor:
    """非阻塞后台 TLS 到期巡检器：防止网络推送超时阻塞调度主循环，且同一时刻最多跑一轮。"""

    def __init__(self, checker: Callable[..., dict[str, Any]] = maa_tls.check_cert_expiry_and_notify) -> None:
        self._checker = checker
        self._lock = threading.Lock()
        self._running = False
        self._thread: threading.Thread | None = None

    def trigger(
        self,
        cert_path: Path,
        state_path: Path,
        *,
        warn_days: int,
        served_info: Mapping[str, Any] | None = None,
    ) -> bool:
        with self._lock:
            if self._running:
                return False
            self._running = True

        def _worker() -> None:
            try:
                self._checker(
                    cert_path,
                    state_path,
                    warn_days=warn_days,
                    served_info=served_info,
                )
            except Exception as exc:  # noqa: BLE001 — (c) 后台 TLS 巡检异常不阻断调度主循环
                print(f"tls cert check failed: {type(exc).__name__}: {exc}", file=sys.stderr, flush=True)
            finally:
                with self._lock:
                    self._running = False

        t = threading.Thread(target=_worker, name="wados-tls-check", daemon=True)
        self._thread = t
        t.start()
        return True

    def wait(self, timeout: float = 2.0) -> None:
        t = self._thread
        if t is not None and t.ident is not None:
            t.join(timeout=timeout)


def _handle_reload(
    scheduler: DaemonScheduler,
    api_server: maa_api.SafeTLSThreadingHTTPServer | None,
    *,
    daemon_config_path: Path | None = None,
) -> dict[str, bool]:
    """独立容错处理 SIGHUP / reload.flag：调度重载失败（如 config.json 损坏）绝不阻止 TLS 重载。"""
    cfg_path = daemon_config_path or DAEMON_CONFIG_PATH
    result = {"schedule_ok": False, "tls_ok": False}

    try:
        scheduler.reload()
        result["schedule_ok"] = True
        print("wados-maa-daemon reloaded schedule", flush=True)
    except Exception as exc:  # noqa: BLE001 — (a) 调度重载独立容错，不阻断 TLS 证书热重载
        print(f"schedule reload failed: {type(exc).__name__}: {exc}", file=sys.stderr, flush=True)

    if api_server is not None:
        try:
            cur_cfg = load_daemon_config(cfg_path)
            cur_cert, cur_key = _resolve_tls_paths(cur_cfg)
            if cur_cert.is_file() and cur_key.is_file():
                meta = api_server.reload_tls(cur_cert, cur_key)
                _write_active_tls(meta)
                result["tls_ok"] = True
                print(
                    f"wados-maa-api reloaded TLS spki={meta.get('spki_sha256') or '(unavailable)'}",
                    flush=True,
                )
        except Exception as exc:  # noqa: BLE001 — (a) TLS 重载独立容错，异常不退出守护进程
            print(f"tls reload failed: {type(exc).__name__}: {exc}", file=sys.stderr, flush=True)
        try:
            api_server.sse_hub.notify_changed()
        except Exception as exc:  # noqa: BLE001 — (c) SSE 唤醒失败不影响主循环
            print(f"sse notify_changed failed: {type(exc).__name__}: {exc}", file=sys.stderr, flush=True)

    return result


def run_forever(*, poll_interval: float = 10.0, enable_api: bool = True) -> int:
    ensure_private_dir(DAEMON_DIR)
    atomic_write_text(DAEMON_PID_PATH, f"{os.getpid()}\n", mode=0o600)
    scheduler = DaemonScheduler()
    cert_monitor = AsyncCertMonitor()
    stop_flag = False
    reload_flag = False
    api_server: maa_api.SafeTLSThreadingHTTPServer | None = None
    api_thread: threading.Thread | None = None
    api_ctx: maa_api.APIContext | None = None
    resign_monitor = ResignMonitor(app_active=lambda: api_ctx is not None and api_ctx.app_active())

    def _on_stop(_signum: int, _frame: object) -> None:
        nonlocal stop_flag
        stop_flag = True

    def _on_reload(_signum: int, _frame: object) -> None:
        nonlocal reload_flag
        reload_flag = True

    signal.signal(signal.SIGTERM, _on_stop)
    signal.signal(signal.SIGINT, _on_stop)
    signal.signal(signal.SIGHUP, _on_reload)

    daemon_cfg = load_daemon_config(DAEMON_CONFIG_PATH)
    cert_path, key_path = _resolve_tls_paths(daemon_cfg)
    if enable_api and bool(daemon_cfg.get("api_enabled", True)):
        if cert_path.is_file() and key_path.is_file():
            try:
                allowed = daemon_cfg.get("allowed_cidrs")
                allowed_cidrs = (
                    tuple(str(item) for item in allowed)
                    if isinstance(allowed, list) and allowed
                    else maa_api.DEFAULT_ALLOWED_CIDRS
                )
                ctx = maa_api.APIContext.from_default_paths(
                    allowed_cidrs=allowed_cidrs,
                    handshake_timeout=float(daemon_cfg.get("tls_handshake_timeout", maa_api.DEFAULT_HANDSHAKE_TIMEOUT)),
                    sse_keepalive_seconds=float(
                        daemon_cfg.get("sse_keepalive_seconds", maa_api.DEFAULT_SSE_KEEPALIVE_SECONDS)
                    ),
                    on_schedule_reload=scheduler.reload,
                )
                api_ctx = ctx
                api_host = str(daemon_cfg.get("api_host") or "0.0.0.0")
                api_port = int(daemon_cfg.get("api_port") or 18170)
                api_server = maa_api.create_server(
                    api_host,
                    api_port,
                    ctx,
                    cert_path=cert_path,
                    key_path=key_path,
                )
                api_thread = threading.Thread(
                    target=api_server.serve_forever,
                    name="wados-maa-api",
                    daemon=True,
                )
                api_thread.start()
                _write_active_tls(api_server.get_active_cert_info())
                print(
                    f"wados-maa-api listening on https://{api_host}:{api_port} cert={cert_path}",
                    flush=True,
                )
            except Exception as exc:  # noqa: BLE001 — (a) API 启动异常不阻断内置调度器运行
                print(
                    f"wados-maa-api failed to start: {type(exc).__name__}: {exc}",
                    file=sys.stderr,
                    flush=True,
                )
                api_server = None
        else:
            print(
                f"wados-maa-api skipped: TLS cert/key not found ({cert_path}); run daemon/init_daemon.py first",
                file=sys.stderr,
                flush=True,
            )

    print(
        f"wados-maa-daemon started pid={os.getpid()} lock={RUN_LOCK_PATH}",
        flush=True,
    )
    try:
        while not stop_flag:
            if reload_flag or RELOAD_FLAG_PATH.is_file():
                reload_flag = False
                try:
                    RELOAD_FLAG_PATH.unlink(missing_ok=True)
                except OSError:
                    pass
                _handle_reload(scheduler, api_server, daemon_config_path=DAEMON_CONFIG_PATH)
            try:
                scheduler.tick()
            except Exception as exc:  # noqa: BLE001 — (a) 守护进程顶层兜底，单拍异常不退出
                print(f"scheduler tick failed: {type(exc).__name__}: {exc}", file=sys.stderr, flush=True)
            try:
                resign_monitor.tick(now_beijing())
            except Exception as exc:  # noqa: BLE001 — (c) 续签派发异常不阻断调度循环
                print(f"ios resign dispatch failed: {type(exc).__name__}: {exc}", file=sys.stderr, flush=True)
            try:
                cur_cfg = load_daemon_config(DAEMON_CONFIG_PATH)
                cur_cert, _cur_key = _resolve_tls_paths(cur_cfg)
                served_info = api_server.get_active_cert_info() if api_server is not None else None
                if served_info is not None or cur_cert.is_file():
                    cert_monitor.trigger(
                        cur_cert,
                        DAEMON_DIR / "tls_check.json",
                        warn_days=int(cur_cfg.get("tls_warn_days", maa_tls.DEFAULT_WARN_DAYS)),
                        served_info=served_info,
                    )
            except Exception as exc:  # noqa: BLE001 — (c) 每日 TLS 到期巡检派发异常不阻断调度循环
                print(f"tls cert check dispatch failed: {type(exc).__name__}: {exc}", file=sys.stderr, flush=True)
            # 短步进睡眠，保证 SIGHUP/SIGTERM 1 秒内响应。
            deadline = time.monotonic() + max(1.0, poll_interval)
            while not stop_flag and not reload_flag and time.monotonic() < deadline:
                if RELOAD_FLAG_PATH.is_file():
                    break
                time.sleep(min(1.0, max(0.1, deadline - time.monotonic())))
    finally:
        if api_server is not None:
            try:
                api_server.shutdown()
                api_server.server_close()
            except Exception as exc:  # noqa: BLE001 — (b) 关闭 API 服务端清理路径
                print(f"api shutdown warning: {type(exc).__name__}: {exc}", file=sys.stderr, flush=True)
        if api_thread is not None:
            api_thread.join(timeout=3.0)
        _clear_active_tls_if_mine()
        # 优雅退出守护进程时绝不杀运行中的业务子进程（已 start_new_session=True）。
        try:
            if DAEMON_PID_PATH.is_file() and DAEMON_PID_PATH.read_text(encoding="utf-8").strip() == str(os.getpid()):
                DAEMON_PID_PATH.unlink(missing_ok=True)
        except OSError:
            pass
        print("wados-maa-daemon stopped", flush=True)
    return 0


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if args == ["--once"]:
        scheduler = DaemonScheduler()
        launched = scheduler.tick()
        print(json.dumps({"ok": True, "launched": launched}, ensure_ascii=False))
        return 0
    if args == ["--no-api"]:
        return run_forever(enable_api=False)
    return run_forever()


if __name__ == "__main__":
    raise SystemExit(main())
