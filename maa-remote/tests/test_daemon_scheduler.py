"""内置调度器（`maa_daemon.py`）与 `wados-maa-launcher.swift` 离线单测（S1-5）。"""

from __future__ import annotations

import os
import shutil
import signal
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "tests"))

import _isolation  # noqa: E402
import _helpers  # noqa: E402
import maa_common  # noqa: E402
import maa_daemon  # noqa: E402
from _helpers import BEIJING  # noqa: E402

_DEVICE_GUARDS: list = []
_MODULE_PATCHES: list = []


def setUpModule() -> None:
    _DEVICE_GUARDS[:] = _isolation.guard_devices()
    _MODULE_PATCHES[:] = _helpers.start_module_patches()


def tearDownModule() -> None:
    _helpers.stop_patches(_MODULE_PATCHES)
    for item in reversed(_DEVICE_GUARDS):
        item.stop()
    _isolation.assert_shared_home_clean()


class FakeProc:
    def __init__(self, pid: int, code: int | None = None) -> None:
        self.pid = pid
        self.code = code

    def poll(self) -> int | None:
        return self.code


class SchedulerHarness(unittest.TestCase):
    """`DaemonScheduler` 的离线夹具：时钟、配置、锁、派发全由用例控制，状态和场次索引落临时目录。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="daemon-sched-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.state_path = self.root / "scheduler.json"
        self.daemon_cfg_path = self.root / "daemon.json"
        self.now = datetime(2026, 11, 21, 7, 50, tzinfo=BEIJING)
        self.config: dict[str, Any] = {
            "session_schedule": {
                "am": {"time": "08:00", "enabled": True},
                "pm": {"time": "22:00", "enabled": True},
            },
            "manual_run_blackout_minutes": 30,
        }
        self.run_locked = False
        self.watch_locked = False
        self.spawned: list[tuple[list[str], FakeProc]] = []
        self.signals: list[tuple[int, int]] = []
        self.group_signals: list[tuple[int, int]] = []
        self._next_pid = 10000
        self.runs_dir = self.root / "runs"
        self.holder: dict[str, Any] | None = None

    def _make_scheduler(self) -> maa_daemon.DaemonScheduler:
        def spawner(argv: list[str]) -> FakeProc:
            self._next_pid += 1
            proc = FakeProc(self._next_pid, code=None)
            self.spawned.append((argv, proc))
            return proc

        return maa_daemon.DaemonScheduler(
            state_path=self.state_path,
            daemon_config_path=self.daemon_cfg_path,
            scripts_dir=self.root / "scripts",
            python_bin="/usr/bin/python3",
            clock=lambda: self.now,
            config_loader=lambda: self.config,
            run_lock_probe=lambda: self.run_locked,
            watch_lock_probe=lambda: self.watch_locked,
            spawner=spawner,
            signaler=lambda pid, sig: self.signals.append((pid, sig)),
            group_signaler=lambda pgid, sig: self.group_signals.append((pgid, sig)),
            runs_dir=self.runs_dir,
            lock_holder=lambda: self.holder,
        )



class DaemonSchedulerTests(SchedulerHarness):
    def test_catchup_rules_same_day_2h_limit_midnight_and_blackout(self) -> None:
        # 1. 迟到 90 分钟且同一北京自然日、不在另一场保护窗 → 允许补跑
        sched = datetime(2026, 11, 21, 8, 0, tzinfo=BEIJING)
        decision, reason = maa_daemon.evaluate_catchup(
            "daily_am", sched, datetime(2026, 11, 21, 9, 30, tzinfo=BEIJING), self.config
        )
        self.assertEqual(decision, "run", reason)
        self.assertIn("补跑", reason)

        # 2. 迟到超过 2 小时 → missed
        decision, _ = maa_daemon.evaluate_catchup(
            "daily_am", sched, datetime(2026, 11, 21, 10, 1, tzinfo=BEIJING), self.config
        )
        self.assertEqual(decision, "missed")

        # 3. 跨零点（23:00 晚场次日 00:30，虽然仅过 1.5 小时但跨北京自然日）→ missed
        late_cfg = {
            "session_schedule": {
                "am": {"time": "08:00", "enabled": True},
                "pm": {"time": "23:00", "enabled": True},
            },
            "manual_run_blackout_minutes": 30,
        }
        decision, reason = maa_daemon.evaluate_catchup(
            "daily_pm",
            datetime(2026, 11, 21, 23, 0, tzinfo=BEIJING),
            datetime(2026, 11, 22, 0, 30, tzinfo=BEIJING),
            late_cfg,
        )
        self.assertEqual(decision, "missed")
        self.assertIn("跨北京自然日", reason)

        # 4. 挤入下一场保护窗口（am 11:00 迟到 1.5h 到 12:30，而 pm 设在 12:45，已进 30 分钟保护窗）→ missed
        tight_cfg = {
            "session_schedule": {
                "am": {"time": "11:00", "enabled": True},
                "pm": {"time": "12:45", "enabled": True},
            },
            "manual_run_blackout_minutes": 30,
        }
        decision, reason = maa_daemon.evaluate_catchup(
            "daily_am",
            datetime(2026, 11, 21, 11, 0, tzinfo=BEIJING),
            datetime(2026, 11, 21, 12, 30, tzinfo=BEIJING),
            tight_cfg,
        )
        self.assertEqual(decision, "missed")
        self.assertIn("保护窗口", reason)

    def test_same_session_catchup_runs_plan_card_strictly_before_daily(self) -> None:
        # 08:20 醒来：早场计划卡（07:50）与早场日常（08:00）均在 2 小时补跑窗内
        self.now = datetime(2026, 11, 21, 8, 20, tzinfo=BEIJING)
        sched = self._make_scheduler()

        first = sched.tick()
        self.assertIn("plan_card_am", first)
        self.assertNotIn("daily_am", first)

        # 计划卡还没跑完，下一拍绝不拉起 daily_am
        self.now = datetime(2026, 11, 21, 8, 21, tzinfo=BEIJING)
        self.assertNotIn("daily_am", sched.tick())

        # 计划卡退出后，下一拍立刻拉起 daily_am
        plan_proc = next(proc for argv, proc in self.spawned if "maa_plan_card.py" in argv[1])
        plan_proc.code = 0
        self.now = datetime(2026, 11, 21, 8, 22, tzinfo=BEIJING)
        third = sched.tick()
        self.assertEqual(third, ["daily_am"])

    def _seed_am_done(self, status: str = "ok") -> None:
        maa_common.atomic_write_json(
            self.state_path,
            {
                "jobs": {
                    "plan_card_am": {"last_slot": "2026-11-21T07:50", "last_status": status},
                    "daily_am": {"last_slot": "2026-11-21T08:00", "last_status": status},
                }
            },
        )

    def _set_am(self, hhmm: str) -> None:
        self.config["session_schedule"]["am"]["time"] = hhmm

    def test_moving_a_finished_session_earlier_or_later_never_reruns_it(self) -> None:
        """S1：早场 08:00 跑完，当天改早一点（下一拍会补跑）或改晚一点（到点会跑）都不再派发。"""
        self.now = datetime(2026, 11, 21, 8, 0, tzinfo=BEIJING)
        maa_common.atomic_write_json(
            self.state_path,
            {"jobs": {"plan_card_am": {"last_slot": "2026-11-21T07:50", "last_status": "ok"}}},
        )
        sched = self._make_scheduler()
        self.assertIn("daily_am", sched.tick())
        sched.active["daily_am"].proc.code = 0
        self.now = datetime(2026, 11, 21, 8, 30, tzinfo=BEIJING)
        sched.tick()
        self.assertEqual(sched.state.entry("daily_am")["last_status"], "ok")

        # 改早：10:00 改成 09:00，在 2 小时补跑窗里
        self._set_am("09:00")
        self.now = datetime(2026, 11, 21, 10, 0, tzinfo=BEIJING)
        launched = sched.tick()
        self.assertNotIn("plan_card_am", launched)
        self.assertNotIn("daily_am", launched)

        # 改晚：改成 11:00，到点也不跑
        self._set_am("11:00")
        for moment in (datetime(2026, 11, 21, 10, 50, tzinfo=BEIJING), datetime(2026, 11, 21, 11, 0, tzinfo=BEIJING)):
            self.now = moment
            launched = sched.tick()
            self.assertNotIn("plan_card_am", launched)
            self.assertNotIn("daily_am", launched)

        daily_spawns = [argv for argv, _proc in self.spawned if "maa_daily.py" in argv[1]]
        self.assertEqual(len(daily_spawns), 1)
        self.assertEqual(sched.state.entry("daily_am")["last_slot"], "2026-11-21T08:00")
        self.assertEqual(sched.state.entry("daily_am")["last_status"], "ok")

    def test_a_missed_session_moved_later_still_runs(self) -> None:
        self._seed_am_done(status="missed")
        self._set_am("11:00")
        self.now = datetime(2026, 11, 21, 10, 50, tzinfo=BEIJING)
        sched = self._make_scheduler()
        self.assertIn("plan_card_am", sched.tick())
        sched.active["plan_card_am"].proc.code = 0
        self.now = datetime(2026, 11, 21, 11, 0, tzinfo=BEIJING)
        self.assertIn("daily_am", sched.tick())
        self.assertEqual(sched.state.entry("daily_am")["last_slot"], "2026-11-21T11:00")

    def test_moving_an_unrun_session_more_than_two_hours_back_is_still_missed(self) -> None:
        self._set_am("09:00")
        self.now = datetime(2026, 11, 21, 12, 0, tzinfo=BEIJING)
        sched = self._make_scheduler()
        launched = sched.tick()
        self.assertNotIn("daily_am", launched)
        self.assertEqual(sched.state.entry("daily_am")["last_status"], "missed")
        self.assertEqual(sched.state.entry("daily_am")["last_slot"], "2026-11-21T09:00")

    def test_moving_the_morning_time_in_the_afternoon_keeps_ok(self) -> None:
        """下午改早场时间：不把当天的 ok 覆盖成 missed（iOS 设置页不误报错过）。"""
        self._seed_am_done(status="ok")
        self._set_am("09:00")
        self.now = datetime(2026, 11, 21, 15, 0, tzinfo=BEIJING)
        sched = self._make_scheduler()
        sched.tick()
        for key, slot in (("plan_card_am", "2026-11-21T07:50"), ("daily_am", "2026-11-21T08:00")):
            entry = sched.state.entry(key)
            self.assertEqual(entry["last_status"], "ok")
            self.assertEqual(entry["last_slot"], slot)
            self.assertNotIn("missed_at", entry)

    def test_next_run_agrees_with_tick_after_the_time_is_changed(self) -> None:
        self._set_am("11:00")
        self.now = datetime(2026, 11, 21, 10, 0, tzinfo=BEIJING)
        daemon_cfg = maa_daemon.default_daemon_config()
        tomorrow = datetime(2026, 11, 22, 11, 0, tzinfo=BEIJING)
        today = datetime(2026, 11, 21, 11, 0, tzinfo=BEIJING)
        self.assertEqual(
            maa_daemon.next_run_for("daily_am", self.config, daemon_cfg, self.now, "2026-11-21T08:00", "ok"),
            tomorrow,
        )
        self.assertEqual(
            maa_daemon.next_run_for("daily_am", self.config, daemon_cfg, self.now, "2026-11-21T08:00", "missed"),
            today,
        )
        # 昨天的槽位不影响今天
        self.assertEqual(
            maa_daemon.next_run_for("daily_am", self.config, daemon_cfg, self.now, "2026-11-20T08:00", "ok"),
            today,
        )

        # scheduler.json 写的下一次和 tick 的决定一致：今天已跑过就是明天，到点确实不跑
        self._seed_am_done(status="ok")
        sched = self._make_scheduler()
        sched.tick()
        saved = maa_common.load_json(self.state_path, {})
        self.assertEqual(saved["jobs"]["daily_am"]["next_run_at"], tomorrow.isoformat())
        self.now = today
        self.assertNotIn("daily_am", sched.tick())

    def test_depot_defaults_disabled_and_respects_daemon_json(self) -> None:
        self.now = datetime(2026, 11, 21, 4, 30, tzinfo=BEIJING)
        sched = self._make_scheduler()
        self.assertNotIn("depot", sched.tick())

        maa_common.atomic_write_json(self.daemon_cfg_path, {"depot_enabled": True})
        self.assertIn("depot", sched.tick())

    def test_daily_hard_timeout_sends_sigint_then_sigkill_and_exempts_other_jobs(self) -> None:
        self.now = datetime(2026, 11, 21, 8, 0, tzinfo=BEIJING)
        # 标记 plan_card_am 已完成，让本拍直接拉起 daily_am 和 activity_watch
        maa_common.atomic_write_json(
            self.state_path,
            {"jobs": {"plan_card_am": {"last_slot": "2026-11-21T07:50"}}},
        )
        sched = self._make_scheduler()
        launched = sched.tick()
        self.assertIn("daily_am", launched)
        self.assertIn("activity_watch", launched)
        daily_pid = sched.active["daily_am"].proc.pid
        watch_pid = sched.active["activity_watch"].proc.pid

        # 过 59 分钟：未超时
        self.now = datetime(2026, 11, 21, 8, 59, tzinfo=BEIJING)
        sched.tick()
        self.assertEqual(self.signals, [])

        # 过 60 分钟：仅对 daily_am 发 SIGINT，绝不对非日常任务发信号
        self.now = datetime(2026, 11, 21, 9, 0, tzinfo=BEIJING)
        sched.tick()
        # SIGINT 只给 maa_daily 本身（它自己优雅收掉 maa-cli），不发给整组
        self.assertEqual(self.signals, [(daily_pid, signal.SIGINT)])
        self.assertEqual(self.group_signals, [])
        self.assertNotIn(watch_pid, [pid for pid, _ in self.signals])

        # 宽限 89 秒内不 SIGKILL
        self.now = datetime(2026, 11, 21, 9, 1, 29, tzinfo=BEIJING)
        sched.tick()
        self.assertEqual(len(self.signals), 1)
        self.assertEqual(self.group_signals, [])

        # 宽限满 90 秒仍未退出 → 对整个进程组 SIGKILL（X1：连同同组的 maa-cli）
        self.now = datetime(2026, 11, 21, 9, 1, 30, tzinfo=BEIJING)
        sched.tick()
        self.assertEqual(self.signals, [(daily_pid, signal.SIGINT)])
        self.assertEqual(self.group_signals, [(daily_pid, signal.SIGKILL)])
        self.assertEqual(sched.state.entry("daily_am")["last_status"], "timeout_killed")

        # 只杀一次
        self.now = datetime(2026, 11, 21, 9, 2, 30, tzinfo=BEIJING)
        sched.tick()
        self.assertEqual(len(self.group_signals), 1)

    def test_hard_timeout_kill_swallows_a_group_that_is_already_gone(self) -> None:
        self.now = datetime(2026, 11, 21, 8, 0, tzinfo=BEIJING)
        maa_common.atomic_write_json(
            self.state_path,
            {"jobs": {"plan_card_am": {"last_slot": "2026-11-21T07:50"}}},
        )
        sched = self._make_scheduler()

        def gone(_pid: int, _sig: int) -> None:
            raise ProcessLookupError

        sched.signaler = gone
        sched.group_signaler = gone
        sched.tick()
        self.now = datetime(2026, 11, 21, 9, 0, tzinfo=BEIJING)
        sched.tick()
        self.now = datetime(2026, 11, 21, 9, 1, 30, tzinfo=BEIJING)
        sched.tick()
        self.assertEqual(sched.state.entry("daily_am")["last_status"], "timeout_killed")

    def test_default_hard_kill_targets_the_process_group(self) -> None:
        sched = maa_daemon.DaemonScheduler(state_path=self.state_path, daemon_config_path=self.daemon_cfg_path)
        self.assertIs(sched.signaler, os.kill)
        self.assertIs(sched.group_signaler, os.killpg)

    def test_restart_does_not_reenter_when_run_lock_is_held_by_surviving_run(self) -> None:
        """守护进程重启后内存 active 为空，但 run.lock 仍被运行中场次持有 → 绝不重复派发。"""
        self.now = datetime(2026, 11, 21, 8, 5, tzinfo=BEIJING)
        maa_common.atomic_write_json(
            self.state_path,
            {"jobs": {"plan_card_am": {"last_slot": "2026-11-21T07:50"}}},
        )
        self.run_locked = True
        sched = self._make_scheduler()
        launched = sched.tick()
        self.assertNotIn("daily_am", launched)

        # 模拟外部场次未写 last_slot 仍在跑，锁释放前始终不重入
        self.now = self.now + timedelta(minutes=1)
        self.assertNotIn("daily_am", sched.tick())

    def test_activity_watch_only_runs_current_slot_without_catching_up_history(self) -> None:
        self.now = datetime(2026, 11, 21, 10, 35, tzinfo=BEIJING)
        sched = self._make_scheduler()
        launched = sched.tick()
        self.assertEqual(launched, ["activity_watch"])
        # 同一 15 分钟槽位内下一拍不重跑
        self.now = datetime(2026, 11, 21, 10, 44, tzinfo=BEIJING)
        sched.active["activity_watch"].proc.code = 0
        self.assertEqual(sched.tick(), [])
        # 进入 10:45 新槽位才跑一次
        self.now = datetime(2026, 11, 21, 10, 45, tzinfo=BEIJING)
        self.assertEqual(sched.tick(), ["activity_watch"])

    def test_launcher_swift_compiles_cleanly_and_plist_has_abandon_process_group(self) -> None:
        plist_text = (ROOT / "daemon" / "io.github.ffkiyo7.wados-maa.daemon.plist").read_text(encoding="utf-8")
        self.assertIn("<key>AbandonProcessGroup</key>", plist_text)
        self.assertIn("<true/>", plist_text)
        for env_key in ("WADOS_MAA_HOME", "PATH", "HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
            self.assertIn(f"<key>{env_key}</key>", plist_text)
        if shutil.which("swiftc"):
            out = self.root / "wados-maa-launcher"
            proc = subprocess.run(
                [
                    "swiftc",
                    "-O",
                    "-warnings-as-errors",
                    str(ROOT / "daemon" / "wados-maa-launcher.swift"),
                    "-o",
                    str(out),
                ],
                capture_output=True,
                text=True,
                check=False,
                timeout=180,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            run = subprocess.run(
                [str(out), sys.executable, "-c", "print('ok-launcher')"],
                capture_output=True,
                text=True,
                check=False,
                timeout=10,
            )
            self.assertEqual(run.returncode, 0, run.stderr)
            self.assertEqual(run.stdout.strip(), "ok-launcher")



class UnrunSessionIndexTests(SchedulerHarness):
    """不变量 #74：定时场没开跑（错过 / 等锁 / 等计划卡 / 崩溃）也在场次索引里留且只留一行。"""

    def _rows(self) -> list[dict[str, Any]]:
        return maa_common.read_run_index(self.runs_dir)

    def _seed(self, jobs: dict[str, dict[str, Any]]) -> None:
        maa_common.atomic_write_json(self.state_path, {"jobs": jobs})

    def _at(self, day: int, hour: int, minute: int = 0) -> datetime:
        return datetime(2026, 11, day, hour, minute, tzinfo=BEIJING)

    def test_a_session_missed_while_the_daemon_was_down_gets_one_row(self) -> None:
        self._seed({
            "plan_card_am": {"last_slot": "2026-11-20T07:50", "last_status": "ok"},
            "daily_am": {"last_slot": "2026-11-20T08:00", "last_status": "ok"},
        })
        self.now = self._at(21, 10, 30)
        sched = self._make_scheduler()
        self.assertNotIn("daily_am", sched.tick())
        sched.tick()
        rows = self._rows()
        self.assertEqual(len(rows), 1)  # 计划卡错过不单记一行；第二拍不重复
        row = rows[0]
        self.assertEqual((row["id"], row["phase"], row["status"], row["failure"]), ("2026-11-21-am-080000", "am", "failed", "missed"))
        self.assertEqual(row["started_at"], self._at(21, 8).isoformat())
        self.assertIsNone(row["finished_at"])
        self.assertIsNone(row["duration_seconds"])
        self.assertEqual(row["recorded_at"], self.now.isoformat())
        self.assertIn("守护进程没在运行", row["detail"])
        self.assertIn("超过 2 小时", row["detail"])
        self.assertEqual(row["schema_version"], maa_common.RUN_INDEX_SCHEMA_VERSION)

    def test_a_missed_session_says_the_machine_was_asleep(self) -> None:
        self.now = self._at(21, 7, 0)
        sched = self._make_scheduler()
        sched.tick()
        self.now = self._at(21, 10, 30)  # 07:00 之后一拍都没走，醒来已过补跑窗
        sched.tick()
        self.assertEqual([r["failure"] for r in self._rows()], ["missed"])
        self.assertIn("没有走拍", self._rows()[0]["detail"])

    def test_waiting_on_the_lock_past_the_window_is_a_lock_conflict(self) -> None:
        self._seed({"plan_card_am": {"last_slot": "2026-11-21T07:50", "last_status": "ok"}})
        self.run_locked = True
        self.holder = {"holder": "copilot", "detail": "OS-EX-1", "since": "2026-11-21T07:40:00+08:00"}
        self.now = self._at(21, 8, 0)
        sched = self._make_scheduler()
        for moment in (self._at(21, 8, 0), self._at(21, 9, 0), self._at(21, 10, 1)):
            self.now = moment
            self.assertNotIn("daily_am", sched.tick())
        rows = self._rows()
        self.assertEqual([(r["phase"], r["failure"]) for r in rows], [("am", "lock_conflict")])
        self.assertIn("抄作业·OS-EX-1（自 07:40）一直占着游戏", rows[0]["detail"])

    def test_a_plan_card_that_never_finishes_is_a_plan_card_failure(self) -> None:
        self.now = self._at(21, 7, 50)
        sched = self._make_scheduler()
        self.assertIn("plan_card_am", sched.tick())  # 计划卡进程一直不退出
        for moment in (self._at(21, 8, 0), self._at(21, 10, 1)):
            self.now = moment
            self.assertNotIn("daily_am", sched.tick())
        self.assertEqual([r["failure"] for r in self._rows()], ["plan_card"])
        self.assertIn("计划卡一直没跑完", self._rows()[0]["detail"])

    def test_a_session_that_already_has_a_row_is_left_alone(self) -> None:
        # 终端里跑过一场早场（索引里有行），守护进程那拍判错过也不再补。
        maa_common.append_run_index(self.runs_dir, {"id": "2026-11-21-am-090000", "phase": "am", "status": "success"})
        self.now = self._at(21, 10, 30)
        self._make_scheduler().tick()
        self.assertEqual(len(self._rows()), 1)

    def test_a_session_still_running_elsewhere_is_left_to_write_its_own_row(self) -> None:
        self.run_locked = True
        self.holder = {"holder": "daily", "detail": "早", "run_id": "2026-11-21-am-075500"}
        self.now = self._at(21, 10, 30)
        sched = self._make_scheduler()
        sched.tick()
        self.assertEqual(self._rows(), [])
        self.assertEqual(sched.state.entry("daily_am")["last_status"], "missed")

    def test_a_session_switched_off_that_day_is_never_recorded(self) -> None:
        self.config["session_schedule"]["am"]["enabled"] = False
        self.now = self._at(21, 7, 0)
        sched = self._make_scheduler()
        sched.tick()
        self.config["session_schedule"]["am"]["enabled"] = True  # 过了补跑窗才打开
        self.now = self._at(21, 10, 30)
        sched.tick()
        self.assertEqual(self._rows(), [])
        self.assertEqual(sched.state.entry("daily_am")["last_status"], "missed")

    def test_days_skipped_entirely_are_backfilled_once(self) -> None:
        self._seed({
            "daily_am": {"last_slot": "2026-11-19T08:00", "last_status": "ok"},
            "daily_pm": {"last_slot": "2026-11-18T22:00", "last_status": "ok"},
        })
        # 11-20 晚场其实跑过（索引里有行），不重复补。
        maa_common.append_run_index(self.runs_dir, {"id": "2026-11-20-pm-220005", "phase": "pm", "status": "success"})
        self.now = self._at(21, 9, 0)
        sched = self._make_scheduler()
        sched.tick()
        sched.tick()
        added = [(r["id"], r["failure"]) for r in self._rows()[1:]]
        self.assertEqual(sorted(added), [
            ("2026-11-19-pm-220000", "missed"), ("2026-11-20-am-080000", "missed"),
        ])
        self.assertTrue(all("过了当天才发现" in r["detail"] for r in self._rows()[1:]))
        self.assertEqual(sched.state.entry("daily_pm")["accounted_through"], "2026-11-20")

    def test_backfill_looks_back_at_most_a_week_and_skips_sessions_now_off(self) -> None:
        self._seed({
            "daily_am": {"last_slot": "2026-11-01T08:00", "last_status": "ok"},
            "daily_pm": {"last_slot": "2026-11-01T22:00", "last_status": "ok"},
        })
        self.config["session_schedule"]["pm"]["enabled"] = False
        self.now = self._at(21, 9, 0)
        self._make_scheduler().tick()
        days = sorted(r["id"][:10] for r in self._rows())
        self.assertEqual(days, [f"2026-11-{d}" for d in range(14, 21)])
        self.assertTrue(all(r["phase"] == "am" for r in self._rows()))

    def test_nothing_is_backfilled_when_the_daemon_stopped_with_the_session_off(self) -> None:
        self._seed({"daily_pm": {"last_slot": "2026-11-18T22:00", "last_status": "ok", "enabled": False}})
        self.now = self._at(21, 9, 0)
        self._make_scheduler().tick()
        self.assertEqual([r["phase"] for r in self._rows()], [])

    def test_a_fresh_install_backfills_nothing(self) -> None:
        self.now = self._at(21, 9, 0)
        self._make_scheduler().tick()
        self.assertEqual(self._rows(), [])

    def _dispatch_am(self) -> maa_daemon.DaemonScheduler:
        self._seed({"plan_card_am": {"last_slot": "2026-11-21T07:50", "last_status": "ok"}})
        self.now = self._at(21, 8, 0)
        sched = self._make_scheduler()
        self.assertIn("daily_am", sched.tick())
        return sched

    def test_a_daily_that_exits_without_a_row_gets_a_crashed_row(self) -> None:
        sched = self._dispatch_am()
        sched.active["daily_am"].proc.code = 1
        self.now = self._at(21, 8, 3)
        sched.tick()
        rows = self._rows()
        self.assertEqual([(r["id"], r["failure"]) for r in rows], [("2026-11-21-am-080000", "crashed")])
        self.assertEqual((rows[0]["finished_at"], rows[0]["duration_seconds"]), (self.now.isoformat(), 180))
        self.assertIn("退出码 1", rows[0]["detail"])

    def test_a_daily_that_wrote_its_own_row_or_succeeded_gets_nothing_more(self) -> None:
        sched = self._dispatch_am()
        maa_common.append_run_index(self.runs_dir, {
            "id": "2026-11-21-am-080001", "phase": "am", "status": "failed", "failure": "startup",
            "started_at": self._at(21, 8, 0).replace(second=1).isoformat(),
        })
        sched.active["daily_am"].proc.code = 1
        self.now = self._at(21, 8, 3)
        sched.tick()
        self.assertEqual(len(self._rows()), 1)

        sched = self._dispatch_am()
        sched.active["daily_am"].proc.code = 0  # 正常退出从不补行
        self.now = self._at(21, 8, 30)
        sched.tick()
        self.assertEqual(len(self._rows()), 1)

    def test_rows_carry_the_plan_card_result_of_that_day(self) -> None:
        self.now = self._at(21, 10, 30)  # 计划卡和日常一起错过
        self._make_scheduler().tick()
        self.assertEqual([r["plan_card"] for r in self._rows()], ["missed"])

    def test_the_daily_dispatched_right_after_its_plan_card_sees_the_result_on_disk(self) -> None:
        self.now = self._at(21, 8, 20)
        seen: list[Any] = []
        sched = self._make_scheduler()
        spawn = sched.spawner

        def spawner(argv: list[str]) -> Any:
            if "maa_daily.py" in argv[1]:
                saved = maa_common.load_json(self.state_path, {})
                seen.append(maa_common.plan_card_status(saved["jobs"]["plan_card_am"], "2026-11-21"))
            return spawn(argv)

        sched.spawner = spawner
        self.assertEqual(sched.tick(), ["plan_card_am", "activity_watch"])
        sched.active["plan_card_am"].proc.code = 1
        self.now = self._at(21, 8, 21)
        self.assertEqual(sched.tick(), ["daily_am"])
        self.assertEqual(seen, ["failed"])

    def test_a_daily_killed_after_the_hard_timeout_gets_a_timeout_row(self) -> None:
        sched = self._dispatch_am()
        for moment in (self._at(21, 9, 0), self._at(21, 9, 2)):
            self.now = moment
            sched.tick()
        sched.active["daily_am"].proc.code = -9
        self.now = self._at(21, 9, 3)
        sched.tick()
        self.assertEqual([r["failure"] for r in self._rows()], ["timeout"])
        self.assertIn("被守护进程停掉", self._rows()[0]["detail"])


if __name__ == "__main__":
    unittest.main()
