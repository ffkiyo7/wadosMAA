"""日常一场（`maa_daily`）：渲染、连接 / 代理失败、熔断、救场、后备关、截图、锁、探测。

从原 `tests/test_maa.py` 按领域拆出；共用桩见 `_helpers.py`。
"""
from __future__ import annotations

import ast
import contextlib
import io
import json
import struct
import sys
import tempfile
import unittest
import unittest.mock
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "tests"))

# 必须先于任何 scripts/ 模块：把 HOME 换成临时目录，碰真实 home / 外网当场炸。
import _isolation  # noqa: E402
import _helpers  # noqa: E402
import maa_action  # noqa: E402
import maa_common  # noqa: E402
import maa_copilot  # noqa: E402
import maa_depot  # noqa: E402
import maa_daily  # noqa: E402
import maa_playcover  # noqa: E402
import deploy  # noqa: E402
from _helpers import BEIJING  # noqa: E402


# 设备层桩见 `_isolation.NoRealGame`：开游戏、TERM、点屏幕、pgrep 一律当场炸。
_DEVICE_GUARDS: list = []
# 网络 / 游戏数据 / PyYAML 三组模块级桩，见 `_helpers.start_module_patches()`。
_MODULE_PATCHES: list = []


def setUpModule() -> None:
    _DEVICE_GUARDS[:] = _isolation.guard_devices()
    _MODULE_PATCHES[:] = _helpers.start_module_patches()


def tearDownModule() -> None:
    _helpers.stop_patches(_MODULE_PATCHES)
    for item in reversed(_DEVICE_GUARDS):
        item.stop()
    _isolation.assert_shared_home_clean()


def isolate_stage_index(case: unittest.TestCase) -> Path:
    """让 `maa_copilot.load_stage_index()` 的缓存写进本用例自己的临时目录。

    `maa_daily.execute()` 走到「理智不够让出刷理智」会建 `stage_index.json`；
    写进共享临时 HOME 的话，后面的用例读到的就是前一个用例建的缓存（DEV_GUIDE §9）。
    """
    tmp = tempfile.TemporaryDirectory()
    case.addCleanup(tmp.cleanup)
    path = Path(tmp.name) / "stage_index.json"
    patcher = patch.object(maa_copilot, "STAGE_INDEX_PATH", path)
    patcher.start()
    case.addCleanup(patcher.stop)
    return path


class RenderingTests(unittest.TestCase):
    def setUp(self) -> None:
        self.plan = maa_common.normalize_plan(
            {"stage": "CE-6", "medicine": "expiring", "tasks": {}}
        )
        self.config: maa_common.Config = {
            "medicine_expire_days": 2,
            "fight_times": 2147483647,
            "recruit_times": 4,
        }

    def test_task_order_and_screenshot_guardrail(self) -> None:
        rendered = maa_daily.render_daily_toml(self.plan, self.config)
        positions = [
            rendered.index(f'type = "{name}"')
            for name in ("StartUp", "Fight", "Infrast", "Recruit", "Mall", "Award", "Custom")
        ]
        self.assertEqual(positions, sorted(positions))
        self.assertNotIn("CloseDown", rendered)
        self.assertIn("stone = 0", rendered)
        self.assertIn("series = 0", rendered)
        self.assertIn("mode = 0", rendered)
        self.assertNotIn("mode = 20000", rendered)
        self.assertIn(
            'facility = ["Mfg", "Trade", "Power", "Control", "Reception", "Office", "Dorm"]',
            rendered,
        )
        self.assertIn('drones = "_NotUse"', rendered)
        self.assertIn("replenish = false", rendered)
        self.assertIn("dorm_trust_enabled = false", rendered)
        self.assertIn("medicine = 0", rendered)
        self.assertIn("medicine_expire_days = 2", rendered)
        self.assertIn("mail = true", rendered)
        self.assertNotIn("mail = false", rendered)
        self.assertIn('name = "每日剿灭"', rendered)
        self.assertIn('stage = "Annihilation"', rendered)
        # 剿灭一场只打一把，不跟 fight_times：周上限分到五天打。
        annihilation_block = rendered[rendered.index('name = "每日剿灭"'):rendered.index('name = "刷理智"')]
        self.assertIn("times = 1\n", annihilation_block)
        self.assertNotIn("weekdays", rendered)
        self.assertNotIn("[[tasks.variants]]", rendered)
        self.assertLess(rendered.index('name = "每日剿灭"'), rendered.index('name = "刷理智"'))
        self.assertIn('name = "返回主界面"', rendered)
        # Every QuickSwitch/ReturnButtons name must carry the "Home@" caller
        # prefix, otherwise `#back` resolves to a non-existent task and the
        # chain errors out after it has already reached the home page.
        self.assertIn(
            'task_names = ["Home", "Home@QuickSwitch@ToHome@Entry", '
            '"Home@QuickSwitch@ToHome@Open", "Home@ReturnButton", '
            '"Home@FromStageSN", "Home@FromAnnihilation"]',
            rendered,
        )
        self.assertNotIn('"QuickSwitch@ToHome"', rendered)
        self.assertNotIn('"ReturnButtons"', rendered)
        for name in maa_daily.HOME_TASK_NAMES[1:]:
            self.assertTrue(name.startswith("Home@"), name)

    def test_persisted_medicine_choice_cannot_disable_fixed_expiry_policy(self) -> None:
        self.plan["medicine"] = "none"
        rendered = maa_daily.render_daily_toml(self.plan, self.config)
        self.assertIn("medicine = 0", rendered)
        self.assertIn("medicine_expire_days = 2", rendered)
        self.assertIn("stone = 0", rendered)

    def _fight_blocks(self, rendered: str) -> list[str]:
        return [block for block in rendered.split("[[tasks]]") if 'type = "Fight"' in block]

    def test_zero_expire_days_eats_no_expiring_medicine_at_all(self) -> None:
        """G3：设置填 0（「一瓶都不吃」）时每个 Fight 块都写 0，不再被抬成 1。"""
        self.config["medicine_expire_days"] = 0
        self.plan["farming_drops"] = {"30012": 10}
        self.plan["farming_fallback_stage"] = "1-7"
        rendered = maa_daily.render_daily_toml(self.plan, self.config)
        blocks = self._fight_blocks(rendered)
        self.assertEqual(len(blocks), 3)  # 剿灭 + 刷理智 + 刷理智·续
        for block in blocks:
            self.assertIn("medicine = 0\n", block)
            self.assertIn("medicine_expire_days = 0\n", block)
            self.assertIn("stone = 0\n", block)
        self.assertNotIn("expiring_medicine", rendered)

    def test_two_expire_days_render_as_two_and_missing_defaults_to_two(self) -> None:
        configs: list[maa_common.Config] = [{"medicine_expire_days": 2}, {}]
        for config in configs:
            with self.subTest(config=config):
                blocks = self._fight_blocks(maa_daily.render_daily_toml(self.plan, config))
                self.assertTrue(blocks)
                for block in blocks:
                    self.assertIn("medicine = 0\n", block)
                    self.assertIn("medicine_expire_days = 2\n", block)
                    self.assertIn("stone = 0\n", block)

    def test_negative_expire_days_clamp_to_zero(self) -> None:
        self.config["medicine_expire_days"] = -3
        for block in self._fight_blocks(maa_daily.render_daily_toml(self.plan, self.config)):
            self.assertIn("medicine_expire_days = 0\n", block)

    def test_zero_fight_times_is_preserved_for_non_combat_commissioning(self) -> None:
        self.config["fight_times"] = 0
        rendered = maa_daily.render_daily_toml(self.plan, self.config)
        self.assertIn("times = 0", rendered)
        self.assertIn("series = 0", rendered)
        self.assertIn("stone = 0", rendered)

    def test_disabling_fight_also_disables_weekly_annihilation(self) -> None:
        self.plan["tasks"]["fight"] = False
        rendered = maa_daily.render_daily_toml(self.plan, self.config)
        self.assertNotIn('stage = "Annihilation"', rendered)
        self.assertNotIn('name = "刷理智"', rendered)

    def test_annihilation_omitted_when_already_done_today(self) -> None:
        self.plan["annihilation"] = False
        rendered = maa_daily.render_daily_toml(self.plan, self.config)
        self.assertNotIn('stage = "Annihilation"', rendered)
        self.assertNotIn('name = "每日剿灭"', rendered)
        self.assertIn('name = "刷理智"', rendered)
        self.assertIn('stage = "CE-6"', rendered)

    def test_annihilation_once_per_cn_game_day(self) -> None:
        plan = maa_common.normalize_plan({"stage": "1-7"})
        monday_am = datetime(2026, 8, 17, 8, 0, tzinfo=BEIJING)
        monday_pm = datetime(2026, 8, 17, 22, 0, tzinfo=BEIJING)
        before_reset = datetime(2026, 8, 18, 3, 59, tzinfo=BEIJING)
        after_reset = datetime(2026, 8, 18, 4, 0, tzinfo=BEIJING)
        self.assertTrue(maa_daily.should_run_annihilation(plan, monday_am, {}))
        last = {"annihilation_game_day": maa_daily.cn_game_day(monday_am)}
        self.assertEqual(last["annihilation_game_day"], "2026-08-17")
        self.assertFalse(maa_daily.should_run_annihilation(plan, monday_pm, last))
        self.assertFalse(maa_daily.should_run_annihilation(plan, before_reset, last))
        self.assertTrue(maa_daily.should_run_annihilation(plan, after_reset, last))
        no_fight = maa_common.normalize_plan({"stage": "1-7", "tasks": {"fight": False}})
        self.assertFalse(maa_daily.should_run_annihilation(no_fight, monday_am, {}))
        attached = maa_daily.attach_annihilation(plan, monday_pm, last)
        self.assertFalse(attached["annihilation"])
        self.assertNotIn("annihilation_skip_reason", attached)

    def test_annihilation_skipped_when_skland_says_this_week_is_full(self) -> None:
        plan = maa_common.normalize_plan({"stage": "1-7"})
        thursday = datetime(2026, 11, 5, 8, 0, tzinfo=BEIJING)

        def roster(current: int, fetched: datetime) -> dict[str, Any]:
            return {"annihilation_weekly": {
                "current": current, "total": 1800,
                "server_current_at": int(fetched.timestamp()),
            }}

        this_monday = datetime(2026, 11, 2, 4, 0, tzinfo=BEIJING)
        last_sunday_night = datetime(2026, 11, 2, 3, 59, tzinfo=BEIJING)
        self.assertEqual(maa_daily.cn_game_week(thursday), "2026-11-02")
        self.assertEqual(maa_daily.cn_game_week(last_sunday_night), "2026-10-26")

        full = maa_daily.attach_annihilation(plan, thursday, {}, roster(1800, this_monday))
        self.assertFalse(full["annihilation"])
        self.assertIn("1800/1800", full["annihilation_skip_reason"])
        # 上周的满额快照不算数；没满、没字段都照常打（读不到一律照常）。
        for snapshot in (
            roster(1800, last_sunday_night),
            roster(1500, thursday),
            {},
            {"annihilation_weekly": {"current": "bad"}},
        ):
            attached = maa_daily.attach_annihilation(plan, thursday, {}, snapshot)
            self.assertTrue(attached["annihilation"], snapshot)
            self.assertNotIn("annihilation_skip_reason", attached)
        # 今天已刷过优先：不去看本周进度，文案仍是「今日已刷过」。
        done = {"annihilation_game_day": maa_daily.cn_game_day(thursday)}
        attached = maa_daily.attach_annihilation(plan, thursday, done, roster(1800, thursday))
        self.assertNotIn("annihilation_skip_reason", attached)

    def test_attach_annihilation_reads_the_skland_roster_file(self) -> None:
        plan = maa_common.normalize_plan({"stage": "1-7"})
        thursday = datetime(2026, 11, 5, 8, 0, tzinfo=BEIJING)
        with tempfile.TemporaryDirectory() as raw:
            path = Path(raw) / "roster.json"
            path.write_text(json.dumps({"chars": {}, "annihilation_weekly": {
                "current": 1800, "total": 1800,
                "server_current_at": int(thursday.timestamp()),
            }}), encoding="utf-8")
            with patch.object(maa_copilot, "ROSTER_PATH", path):
                self.assertFalse(maa_daily.attach_annihilation(plan, thursday, {})["annihilation"])
            path.write_text("{broken", encoding="utf-8")
            with patch.object(maa_copilot, "ROSTER_PATH", path):
                self.assertTrue(maa_daily.attach_annihilation(plan, thursday, {})["annihilation"])

    def test_monday_snapshot_synced_last_week_counts_as_zero(self) -> None:
        """12-07 前每周一早场都被误跳：07:50 读到的是周日晚登录时同步的 1800/1800。"""
        plan = maa_common.normalize_plan({"stage": "1-7"})
        monday_am = datetime(2026, 11, 30, 8, 0, tzinfo=BEIJING)
        sunday_login = datetime(2026, 11, 29, 22, 0, tzinfo=BEIJING)
        stale = {"annihilation_weekly": {
            "current": 1800, "total": 1800,
            # 取数在本周，同步在上周：按同步时间判。
            "server_current_at": int(datetime(2026, 11, 30, 7, 50, tzinfo=BEIJING).timestamp()),
            "synced_at": int(sunday_login.timestamp()),
        }}
        attached = maa_daily.attach_annihilation(plan, monday_am, {}, stale)
        self.assertTrue(attached["annihilation"])
        self.assertNotIn("annihilation_skip_reason", attached)
        self.assertEqual(attached["annihilation_before"]["current"], 0)
        self.assertEqual(attached["annihilation_before"]["total"], 1800)

    def test_progress_adds_own_runs_after_the_skland_sync(self) -> None:
        tuesday_pm = datetime(2026, 12, 1, 22, 0, tzinfo=BEIJING)
        monday_login = datetime(2026, 11, 30, 8, 0, 30, tzinfo=BEIJING)
        roster = {"annihilation_weekly": {
            "current": 0, "total": 1800, "server_current_at": int(monday_login.timestamp()),
            "synced_at": int(monday_login.timestamp()),
        }}
        last_run = {"annihilation_ledger": {"week": "2026-11-30", "runs": [
            # 周一早场登录后打的：森空岛还没看到，补上。
            {"at": "2026-11-30T08:02:00+08:00", "orundum": 370},
            {"at": "2026-12-01T08:02:00+08:00", "orundum": 370},
        ]}}
        progress = maa_daily.annihilation_progress(roster, last_run, tuesday_pm)
        self.assertEqual(progress, {
            "current": 740, "total": 1800, "synced_at": monday_login.isoformat(),
        })
        # 周二晚登录同步后森空岛已经算进这两把：不再重复加。
        tuesday_login = datetime(2026, 12, 1, 22, 0, 30, tzinfo=BEIJING)
        synced = {"annihilation_weekly": {
            "current": 740, "total": 1800, "server_current_at": int(tuesday_login.timestamp()),
            "synced_at": int(tuesday_login.timestamp()),
        }}
        self.assertEqual(maa_daily.annihilation_progress(synced, last_run, tuesday_pm)["current"], 740)
        # 上周的帐不算；森空岛和帐都没有时不知道。
        next_week = datetime(2026, 12, 7, 8, 0, tzinfo=BEIJING)
        self.assertEqual(maa_daily.annihilation_progress({}, last_run, next_week), None)
        self.assertEqual(maa_daily.annihilation_progress({}, {}, tuesday_pm), None)
        # 只有帐、没有森空岛：按帐算。
        self.assertEqual(maa_daily.annihilation_progress({}, last_run, tuesday_pm)["current"], 740)

    def test_five_mornings_fill_the_week_one_run_each(self) -> None:
        plan = maa_common.normalize_plan({"stage": "1-7"})
        last_run: dict[str, Any] = {}
        played = []
        for day in range(7):
            for hour in (8, 22):
                at = datetime(2026, 11, 30, hour, 0, tzinfo=BEIJING) + timedelta(days=day)
                attached = maa_daily.attach_annihilation(plan, at, last_run, {})
                if not attached["annihilation"]:
                    continue
                played.append(at.strftime("%m-%d %H"))
                gained = min(370, 1800 - sum(r["orundum"] for r in maa_daily.annihilation_week_runs(last_run, at)))
                with patch.object(maa_daily, "now_beijing", return_value=at):
                    last_run.update(maa_daily.settle_annihilation(
                        attached, [f"Drops: 合成玉 × {gained}"], at, last_run
                    ))
        self.assertEqual(played, ["11-30 08", "12-01 08", "12-02 08", "12-03 08", "12-04 08"])
        saturday = datetime(2026, 12, 5, 8, 0, tzinfo=BEIJING)
        skipped = maa_daily.attach_annihilation(plan, saturday, last_run, {})
        self.assertIn("1800/1800", skipped["annihilation_skip_reason"])

    def test_morning_without_orundum_retries_in_the_evening(self) -> None:
        plan = maa_common.normalize_plan({"stage": "1-7"})
        morning = datetime(2026, 12, 2, 8, 0, tzinfo=BEIJING)
        attached = maa_daily.attach_annihilation(plan, morning, {}, {})
        # 进了剿灭但没拿到合成玉：不记「今天打过」。
        self.assertEqual(maa_daily.settle_annihilation(attached, ["[每日剿灭] Completed"], morning, {}), {})
        evening = datetime(2026, 12, 2, 22, 0, tzinfo=BEIJING)
        self.assertTrue(maa_daily.attach_annihilation(plan, evening, {}, {})["annihilation"])
        # 没排剿灭的场次不记帐，哪怕日志里有合成玉。
        self.assertEqual(maa_daily.settle_annihilation(
            {**plan, "annihilation": False}, ["Drops: 合成玉 × 370"], morning, {}
        ), {})
        with patch.object(maa_daily, "now_beijing", return_value=morning):
            settled = maa_daily.settle_annihilation(attached, ["Drops: 合成玉 × 370"], morning, {})
        self.assertEqual(settled["annihilation_game_day"], "2026-12-02")
        self.assertEqual(settled["annihilation_ledger"]["week"], "2026-11-30")
        self.assertEqual([r["orundum"] for r in settled["annihilation_ledger"]["runs"]], [370])
        self.assertFalse(maa_daily.attach_annihilation(plan, evening, settled, {})["annihilation"])

    def test_annihilation_report_line_shows_real_progress(self) -> None:
        before: Any = {"current": 360, "total": 1800, "synced_at": ""}
        line = ["Drops: 合成玉 × 370"]
        self.assertEqual(maa_daily.annihilation_detail(line, before), "合成玉 +370；本周 360 → 730/1800")
        self.assertEqual(maa_daily.annihilation_detail(line, None), "合成玉 +370")
        self.assertEqual(maa_daily.annihilation_detail([], before), "没拿到合成玉，下一场再打")
        plan = maa_common.normalize_plan({"stage": "1-7"})
        plan["annihilation"] = True
        plan["annihilation_before"] = before
        summary = maa_daily.extract_summary(
            ["StartUp Completed", "[每日剿灭] Completed", "total drops: 合成玉 × 370", "[刷理智] Completed"],
            [], plan=plan, ok=True,
        )
        self.assertIn("☄️ 每日剿灭：✅ 完成（合成玉 +370；本周 360 → 730/1800）", summary)
        self.assertNotIn("1800 合成玉/周", summary)

    def test_refresh_after_run_only_when_the_game_logged_in_and_never_raises(self) -> None:
        import maa_skland

        with patch.object(maa_skland, "load_skland_state", return_value={"hg_token": "t"}), patch.object(
            maa_skland, "refresh_roster"
        ) as refresh:
            maa_daily.refresh_skland_after_run(False)
            refresh.assert_not_called()
            maa_daily.refresh_skland_after_run(True)
            refresh.assert_called_once_with()
            refresh.side_effect = RuntimeError("skland HTTP 500")
            with contextlib.redirect_stderr(io.StringIO()) as err:
                maa_daily.refresh_skland_after_run(True)
            self.assertIn("跑完后刷新森空岛失败", err.getvalue())
        with patch.object(maa_skland, "load_skland_state", return_value=None), patch.object(
            maa_skland, "refresh_roster"
        ) as refresh:
            maa_daily.refresh_skland_after_run(True)
            refresh.assert_not_called()

    def test_plan_today_carries_this_weeks_annihilation_progress(self) -> None:
        now = maa_common.now_beijing()
        last_run = {
            "annihilation_game_day": maa_daily.cn_game_day(now),
            "annihilation_ledger": {
                "week": maa_daily.cn_game_week(now),
                "runs": [{"at": now.isoformat(), "orundum": 370}],
            },
        }
        with tempfile.TemporaryDirectory() as raw:
            last_run_path = Path(raw) / "last_run.json"
            last_run_path.write_text(json.dumps(last_run), encoding="utf-8")
            with patch.object(maa_daily, "LAST_RUN_PATH", last_run_path), patch.object(
                maa_daily, "_load_skland_roster", return_value={}
            ), patch.object(maa_action, "load_config", return_value={}), patch.object(
                maa_common, "session_override", return_value={}
            ), patch("maa_plan_card._stage_choices", return_value=[]):
                _ok, _message, data = maa_action.plan_today()
            self.assertEqual(
                data["annihilation"],
                {"current": 370, "total": 1800, "synced_at": "", "done_today": True},
            )
            last_run_path.write_text("{}", encoding="utf-8")
            with patch.object(maa_daily, "LAST_RUN_PATH", last_run_path), patch.object(
                maa_daily, "_load_skland_roster", return_value={}
            ):
                self.assertIsNone(maa_daily.annihilation_status(now))

    def test_summary_names_weekly_full_annihilation_skip(self) -> None:
        plan = maa_common.normalize_plan({"stage": "1-7"})
        plan["annihilation"] = False
        plan["annihilation_skip_reason"] = "本周剿灭合成玉已满（1800/1800），本场跳过"
        summary = maa_daily.extract_summary(
            ["StartUp Completed", "[刷理智] Completed"], [], plan=plan, ok=True
        )
        self.assertIn("☄️ 每日剿灭：⏭️ 本周剿灭合成玉已满（1800/1800），本场跳过", summary)
        self.assertNotIn("今日已刷过", summary)

    def test_annihilation_orundum_reads_summary_then_per_run_drops(self) -> None:
        per_run = [
            "Drops: 初级作战记录 × 10, 合成玉 × 370, 声望 × 250, 龙门币 × 250",
            "Drops: 固源岩 × 3, 龙门币 × 720",
        ]
        # 场次被掐掉、没有汇总：逐把加起来；刷理智的掉落不掺进来。
        self.assertEqual(maa_daily.annihilation_orundum(per_run), 370)
        summary = per_run + [
            "[每日剿灭] 08:00:49 - 08:01:30 (41s) Completed",
            "Fight 米诺斯 1 times, drops:",
            "1. 初级作战记录 × 10, 合成玉 × 370, 声望 × 250, 龙门币 × 250",
            "total drops: 初级作战记录 × 10, 合成玉 × 370, 声望 × 250, 龙门币 × 250",
        ]
        self.assertEqual(maa_daily.annihilation_orundum(summary), 370)
        # 进了剿灭但没拿到合成玉（已满 / 没点开）：0，下一场再打。
        self.assertEqual(maa_daily.annihilation_orundum(["StartUp Completed", "[每日剿灭] Completed"]), 0)

    def test_skip_only_silences_the_automatic_sessions(self) -> None:
        skipped = maa_common.normalize_plan({"skip": True})
        running = maa_common.normalize_plan({"skip": False})
        self.assertTrue(maa_daily.should_skip(skipped, "am"))
        self.assertTrue(maa_daily.should_skip(skipped, "pm"))
        # 手动场是明确指令，否则「跳过今天」之后就完全没法开跑了。
        self.assertFalse(maa_daily.should_skip(skipped, "now"))
        for phase in ("am", "pm", "now"):
            self.assertFalse(maa_daily.should_skip(running, phase))

    def test_phase_uses_cron_workdir_marker(self) -> None:
        at = datetime(2026, 8, 2, 16, 0, tzinfo=BEIJING)
        self.assertEqual(maa_daily.select_phase(["maa_daily.py"], at, Path("/tmp/am")), "am")
        self.assertEqual(maa_daily.select_phase(["maa_daily.py"], at, Path("/tmp/pm")), "pm")
        self.assertEqual(maa_daily.select_phase(["maa_daily.py", "now"], at), "now")

    def test_progress_message_stays_under_discord_limit(self) -> None:
        content = maa_daily.progress_content(["x" * 1000 for _ in range(30)])
        self.assertLessEqual(len(content), 1990)
        self.assertNotIn("```", content)
        self.assertNotIn("x" * 50, content)

    def test_progress_and_summary_translate_cli_events(self) -> None:
        lines = [
            "StartUp Start",
            "StartUp Completed",
            "Fight Start",
            "Current sanity: 120/207",
            "Mission started (6 times, use 36 sanity)",
            "Use 1 expiring medicine",
            "Drops: 固源岩: 8, 龙门币: 432",
            'total drops: {"固源岩": 8, "龙门币": 432}',
            "Fight Completed",
            "Infrast Start",
            "EnterFacility Mfg #0",
            "EnterFacility Trade #0",
            "EnterFacility Power #0",
            "EnterFacility Control #0",
            "EnterFacility Reception #0",
            "EnterFacility Office #0",
            "EnterFacility Dorm #0",
            "Infrast Completed",
            "Recruit Start",
            "Recruit Completed",
            "Recruited 4 times",
            "Refreshed 3 times",
            "Mall Start",
            "Mall Completed",
            "Award Start",
            "Award Completed",
            "Custom Start",
            "Custom Completed",
        ]
        plan = maa_common.normalize_plan({"stage": "1-7"})
        progress = maa_daily.progress_content(lines[:4], plan=plan)
        self.assertIn("⚔️ 正在刷 1-7", progress)
        self.assertNotIn("Fight Start", progress)
        summary = maa_daily.extract_summary(lines, [], plan=plan, ok=True)
        self.assertIn("🌟 总体：✅ 成功", summary)
        self.assertIn("关卡 1-7", summary)
        self.assertIn("6 次", summary)
        self.assertIn("临期理智药 ×1", summary)
        self.assertIn("固源岩 ×8", summary)
        self.assertNotIn("固源岩 ×16", summary)
        self.assertIn("制造站 ×1", summary)
        self.assertIn("发电站 ×1", summary)
        self.assertIn("控制中枢 ×1", summary)
        self.assertIn("宿舍 ×1", summary)
        self.assertIn("招募 4 次", summary)
        self.assertIn("🏠 返回主界面：✅ 完成", summary)
        self.assertNotIn("Completed", summary)

    def test_named_fight_summaries_keep_annihilation_separate(self) -> None:
        lines = [
            "Fight Start",
            "Fight Completed",
            "Fight Start",
            "Fight Error",
            "[每周剿灭] Completed",
            "Fight Annihilation 5 times",
            "total drops: 合成玉 ×1800",
            "[刷理智] Error",
            "Fight 1-7 3 times, drops:",
            "total drops: 固源岩 ×3",
        ]
        plan = maa_common.normalize_plan({"stage": "1-7"})
        summary = maa_daily.extract_summary(lines, [], plan=plan, ok=False)
        self.assertIn("☄️ 每日剿灭：✅ 完成（合成玉 +1800）", summary)
        self.assertIn("⚔️ 刷理智：❌ 未完成（关卡 1-7；3 次；掉落 固源岩 ×3）", summary)
        self.assertNotIn("合成玉 ×1800", summary)

    def test_summary_notes_annihilation_already_done(self) -> None:
        plan = maa_common.normalize_plan({"stage": "1-7"})
        plan["annihilation"] = False
        summary = maa_daily.extract_summary(
            ["StartUp Completed", "[刷理智] Completed"],
            [],
            plan=plan,
            ok=True,
        )
        self.assertIn("☄️ 每日剿灭：⏭️ 今日已刷过，本场跳过", summary)
        self.assertNotIn("每日剿灭：⏸️ 未执行", summary)


    def test_maa_run_timeout_terminates_and_returns_124(self) -> None:
        class FakeProcess:
            def __init__(self) -> None:
                self.stdout = io.StringIO("")
                self.stderr = io.StringIO("")
                self.terminated = False

            def poll(self):
                return 0 if self.terminated else None

            def terminate(self) -> None:
                self.terminated = True

            def kill(self) -> None:
                self.terminated = True

            def wait(self, timeout=None):
                return 0

        process = FakeProcess()
        with tempfile.TemporaryDirectory() as raw, patch.object(
            maa_daily.subprocess, "Popen", return_value=process
        ) as popen, patch.object(maa_daily.time, "monotonic", side_effect=[0, 0, 61]):
            log_path = Path(raw) / "test.log"
            code, _stdout, stderr = maa_daily.run_maa(
                {"maa_bin": "/maa", "maa_run_timeout": 60},
                log_path,
                "token",
                "thread",
                "message",
            )
            command = popen.call_args.args[0]
            self.assertNotIn("--log-file", " ".join(command))
            self.assertNotIn("--user-resource", command)
            self.assertIn("maa run 超时", log_path.read_text(encoding="utf-8"))
        self.assertEqual(code, 124)
        self.assertTrue(process.terminated)
        self.assertTrue(any("客户端更新" in line for line in stderr))

    def test_run_maa_tees_both_streams_to_log(self) -> None:
        process = SimpleNamespace(
            stdout=io.StringIO("Summary\nFight Succeeded\n"),
            stderr=io.StringIO("Connecting to device\n"),
            poll=lambda: 0,
            wait=lambda timeout=None: 0,
        )
        with tempfile.TemporaryDirectory() as raw, patch.object(
            maa_daily.subprocess, "Popen", return_value=process
        ):
            log_path = Path(raw) / "maa.log"
            code, stdout, stderr = maa_daily.run_maa(
                {"maa_bin": "/maa"}, log_path, "token", "thread", "message"
            )
            log = log_path.read_text(encoding="utf-8")
        self.assertEqual(code, 0)
        self.assertIn("Summary", stdout)
        self.assertIn("Connecting to device", stderr)
        self.assertIn("Summary", log)
        self.assertIn("Connecting to device", log)

    def test_run_maa_handles_keyboard_interrupt_and_closes_streams(self) -> None:
        class FakeProcess:
            def __init__(self) -> None:
                self.stdout = io.StringIO("partial summary\n")
                self.stderr = io.StringIO("partial progress\n")
                self.terminated = False

            def poll(self):
                return 0 if self.terminated else None

            def terminate(self) -> None:
                self.terminated = True

            def kill(self) -> None:
                self.terminated = True

            def wait(self, timeout=None):
                return 130 if self.terminated else 0

        process = FakeProcess()
        with tempfile.TemporaryDirectory() as raw, patch.object(
            maa_daily.subprocess, "Popen", return_value=process
        ), patch.object(maa_daily.time, "monotonic", side_effect=[0, 0, -1]), patch.object(
            maa_daily.time, "sleep", side_effect=KeyboardInterrupt
        ):
            log_path = Path(raw) / "interrupted.log"
            code, _stdout, stderr = maa_daily.run_maa(
                {"maa_bin": "/maa"}, log_path, "token", "thread", "message"
            )
            log = log_path.read_text(encoding="utf-8")
        self.assertEqual(code, 130)
        self.assertTrue(process.terminated)
        self.assertTrue(any("人工指令" in line for line in stderr))
        self.assertIn("maa run 已按人工指令终止", log)


# 2026-08-07 早场 TO-9 的真实日志骨架：代理指挥失误连着四批，理智全额返还，
# 而 MaaCore 照样判 Fight Completed 并把返还的理智汇总成 `total drops`。
PROXY_WIPEOUT_LOG = [
    "StartUp Completed",
    "Fight Start",
    "Current sanity: 115/207",
    "Mission started (1 times, use 105 sanity)",
    "Drops: 理智 × 105",
    "Current sanity: 116/207",
    "Mission started (5 times, use 105 sanity)",
    "Drops: 理智 × 105",
    "Current sanity: 116/207",
    "Mission started (5 times, use 105 sanity)",
    "Drops: 理智 × 105",
    "Current sanity: 117/207",
    "Fight Completed",
    "Fight TO-9 16 times, drops:",
    "total drops: 理智 × 315",
]


# 2026-08-08 早场的真实日志，一字不改：MaaTouch 没在 MaaCore 的 3 秒窗口内握上手，
# connect 判失败，maa-cli 却照样 start()，StartUpTask 直接 SIGSEGV，35 秒退 1。
CONNECT_CRASH_LOG = [
    "Updating hot update files...",
    "Hot update completed successfully",
    "Connected",
    "TouchModeNotAvailable",
    "StartUp Start",
]


# 2026-11-08 早场（节选，行文一字不改）：游戏窗口被台前调度收进 MAA-Game 的侧边栏，
# 一帧画面都没拿到，MaaCore 还是把每条链跑成 Error 并打印 AllTasksCompleted。
NO_FRAME_LOG = [
    "Updating hot update files...",
    "Hot update completed successfully",
    "Detected connection with PlayTools",
    "Using platform diff resource: iOS",
    "Game is already running!",
    "StartUp Start",
    "ScreencapFailed",
    "ScreencapFailed",
    "截图失败，已尝试把游戏窗口摆回台前。游戏窗口被台前调度收进了侧边栏，后台截图可能失败。"
    "[窗口 143×124 @ (1936, 493)，侧边栏缩略图；屏：(无名) (0, 0)、MAA-Game (1920, 0)]",
    "ScreencapFailed",
    "StartUp Error",
    "Fight Start",
    "ScreencapFailed",
    "Fight Error",
    "Custom Start",
    "ScreencapFailed",
    "Custom Error",
    "AllTasksCompleted",
    "Summary",
    "----------------------------------------",
    "[启动国服] 08:01:11 - 08:02:28 (1m 17s) Error",
    "----------------------------------------",
    "[刷理智] 08:02:29 - 08:02:34 (5s) Error",
    "----------------------------------------",
    "[返回主界面] 08:04:06 - 08:04:21 (15s) Error",
    "Error: Some error occurred during running task!",
]


class ConnectFailureTests(unittest.TestCase):
    def test_a_run_that_never_got_a_frame_is_retried_despite_all_tasks_completed(self) -> None:
        self.assertTrue(maa_daily.never_saw_the_game(NO_FRAME_LOG))
        self.assertEqual(maa_daily.connect_failed(NO_FRAME_LOG, 1), "ScreencapFailed")

    def test_one_line_of_real_output_keeps_all_tasks_completed_as_a_gate(self) -> None:
        # 一旦拿到过画面（哪怕只认出一个按钮），就可能点过东西，不能重开。
        for extra in ("Fight TO-9 1 times, drops:", "FastestWayToScreencap RawByNc 108", "Connected"):
            with self.subTest(extra=extra):
                lines = NO_FRAME_LOG[:12] + [extra] + NO_FRAME_LOG[12:]
                self.assertFalse(maa_daily.never_saw_the_game(lines))
                self.assertEqual(maa_daily.connect_failed(lines, 1), "")

    def test_a_completed_task_still_blocks_a_no_frame_lookalike(self) -> None:
        self.assertEqual(maa_daily.connect_failed(NO_FRAME_LOG + ["Award Completed"], 1), "")

    def test_the_2026_08_08_morning_crash_is_recognised(self) -> None:
        self.assertEqual(
            maa_daily.connect_failed(CONNECT_CRASH_LOG, 1), "TouchModeNotAvailable"
        )

    def test_a_run_that_completed_any_task_is_never_retried(self) -> None:
        # 安全闸门：只要有任务真跑过，重开一趟就会重复已经做完的事。
        lines = CONNECT_CRASH_LOG + ["StartUp Completed", "Infrast Error"]
        self.assertEqual(maa_daily.connect_failed(lines, 1), "")
        self.assertEqual(
            maa_daily.connect_failed(CONNECT_CRASH_LOG + ["AllTasksCompleted"], 1), ""
        )

    def test_our_own_return_codes_are_not_connection_failures(self) -> None:
        for code in (0, 124, maa_daily.PROXY_BREAK_CODE, 130):
            self.assertEqual(maa_daily.connect_failed(CONNECT_CRASH_LOG, code), "", code)

    def test_an_ordinary_failure_without_the_marker_is_not_retried(self) -> None:
        lines = ["Connected", "FastestWayToScreencap RawByNc 108", "StartUp Start"]
        self.assertEqual(maa_daily.connect_failed(lines, 1), "")

    def test_summary_names_the_real_culprit_instead_of_blaming_the_game(self) -> None:
        summary = maa_daily.extract_summary(
            CONNECT_CRASH_LOG,
            [],
            plan=maa_common.normalize_plan({"stage": "TO-9"}),
            ok=False,
            home_verified=False,
            home_verify_detail="识别到 0/8 个主页标识",
        )
        self.assertIn("🚀 登录与首登领取：❌ 中断（没连上游戏（TouchModeNotAvailable）", summary)
        self.assertIn("MaaTools", summary)

    def test_report_note_explains_the_retries(self) -> None:
        payload = maa_daily.report_payload(
            ok=True,
            phase="am",
            plan=maa_common.normalize_plan({"stage": "TO-9"}),
            duration=900,
            summary="",
            screenshot_ok=True,
            screenshot_error="",
            cleanup_errors=[],
            home_verified=True,
            connect_retries=1,
        )
        note = next(f for f in payload["embeds"][0]["fields"] if f["name"] == "备注")
        self.assertIn("已重开 1 趟", note["value"])

    def test_no_note_when_the_first_attempt_connected(self) -> None:
        payload = maa_daily.report_payload(
            ok=True,
            phase="am",
            plan=maa_common.normalize_plan({"stage": "TO-9"}),
            duration=900,
            summary="",
            screenshot_ok=True,
            screenshot_error="",
            cleanup_errors=[],
            home_verified=True,
        )
        self.assertFalse(
            [f for f in payload["embeds"][0]["fields"] if f["name"] == "备注"]
        )


class ConnectRetryTests(unittest.TestCase):
    def _resilient(self, attempts: list[tuple[int, list[str], list[str]]], config: maa_common.Config):
        with tempfile.TemporaryDirectory() as raw:
            log_path = Path(raw) / "run.log"
            with (
                patch.object(maa_daily, "run_maa", side_effect=attempts) as runner,
                patch.object(maa_daily.time, "sleep"),
                patch.object(maa_playcover, "settle_game_window", return_value="") as settle,
                patch.object(maa_playcover, "wait_for_game") as wait,
            ):
                result = maa_daily.run_maa_resilient(
                    {"maa_run_timeout": 3000, **config},
                    log_path,
                    "token",
                    "1",
                    "2",
                    maa_common.normalize_plan({"stage": "TO-9"}),
                )
            self.runner, self.settle, self.wait = runner, settle, wait
            self.log_text = log_path.read_text(encoding="utf-8") if log_path.exists() else ""
        self.offline_retries = result[4]
        return result[:4]

    def test_a_connect_crash_is_retried_and_the_second_attempt_stands(self) -> None:
        code, out, err, retries = self._resilient(
            [
                (1, CONNECT_CRASH_LOG, []),
                (0, ["StartUp Completed", "Fight Completed", "Custom Completed"], []),
            ],
            {},
        )
        self.assertEqual((code, retries), (0, 1))
        # 两趟的日志都留着，第二趟必须是追加而不是覆盖。
        self.assertIn("TouchModeNotAvailable", out)
        self.assertIn("Fight Completed", out)
        self.assertFalse(self.runner.call_args_list[0].kwargs["append"])
        self.assertTrue(self.runner.call_args_list[1].kwargs["append"])
        self.assertIn("等 8s", "".join(err))
        self.assertIn("重开第 1 趟", "".join(err))
        self.assertIn("重开第 1 趟", self.log_text)
        # 重开之前先把游戏窗口摆回台前、等 MaaTools 就绪。
        self.settle.assert_called_once()
        self.wait.assert_called_once()

    def test_a_no_frame_run_is_retried_with_a_restart_allowed(self) -> None:
        # 2026-11-08 早场一趟都没重开；现在重开前的摆窗允许重启游戏（一个键都没点过）。
        code, _out, _err, retries = self._resilient(
            [(1, NO_FRAME_LOG, []), (0, ["Custom Completed"], [])], {}
        )
        self.assertEqual((code, retries), (0, 1))
        self.assertTrue(self.settle.call_args.kwargs["allow_restart"])

    def test_the_settle_trail_opens_the_log_and_is_not_overwritten(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            log_path = Path(raw) / "run.log"
            with patch.object(
                maa_daily, "run_maa", return_value=(0, ["Custom Completed"], [])
            ) as runner:
                maa_daily.run_maa_resilient(
                    {"maa_run_timeout": 3000}, log_path, "token", "1", "2",
                    maa_common.normalize_plan({"stage": "TO-9"}),
                    log_preamble=["摆窗：开始 → 1478×859 @ (2141, 110) 在屏（0.0s）"],
                )
            self.assertTrue(log_path.read_text(encoding="utf-8").startswith("摆窗：开始"))
            self.assertTrue(runner.call_args.kwargs["append"])

    def test_a_healthy_run_is_never_retried(self) -> None:
        code, _out, err, retries = self._resilient([(0, ["Custom Completed"], [])], {})
        self.assertEqual((code, retries), (0, 0))
        self.assertEqual(self.runner.call_count, 1)
        self.assertEqual(err, [])

    def test_retries_stop_at_the_limit_and_say_so(self) -> None:
        code, _out, err, retries = self._resilient(
            [(1, CONNECT_CRASH_LOG, [])] * 3, {"connect_retry_limit": 2}
        )
        self.assertEqual((code, retries), (1, 2))
        self.assertEqual(self.runner.call_count, 3)
        self.assertIn("重试 2 次仍未连上", "".join(err))

    def test_retrying_can_be_turned_off(self) -> None:
        code, _out, err, retries = self._resilient(
            [(1, CONNECT_CRASH_LOG, [])], {"connect_retry_limit": 0}
        )
        self.assertEqual((code, retries), (1, 0))
        self.assertEqual(self.runner.call_count, 1)
        self.assertIn("重试 0 次仍未连上", "".join(err))

    def test_every_attempt_shares_one_timeout_budget(self) -> None:
        self._resilient(
            [(1, CONNECT_CRASH_LOG, []), (0, ["Custom Completed"], [])],
            {"maa_run_timeout": 600},
        )
        budgets = [call.kwargs["timeout"] for call in self.runner.call_args_list]
        self.assertLessEqual(budgets[1], budgets[0])
        self.assertLessEqual(budgets[0], 600)

    def test_no_retry_when_the_budget_cannot_fit_another_attempt(self) -> None:
        # 预算只剩几十秒时重开一趟毫无意义，直接把结果交出去。
        code, _out, err, retries = self._resilient(
            [(1, CONNECT_CRASH_LOG, [])], {"maa_run_timeout": 30}
        )
        self.assertEqual(retries, 0)
        self.assertEqual(self.runner.call_count, 1)
        self.assertIn("仍未连上", "".join(err))

    def test_the_failed_attempt_feeds_the_next_progress_message(self) -> None:
        self._resilient(
            [(1, CONNECT_CRASH_LOG, []), (0, ["Custom Completed"], [])], {}
        )
        carried = self.runner.call_args_list[1].kwargs["carry_lines"]
        self.assertIn("TouchModeNotAvailable", carried)


# 2026-11-09 早场原样：游戏一开就弹「获取网络配置失败，请重新登录」，StartUp 点确认 6 次
# 仍报 Completed，之后每条任务撞弹窗就停，信用商店 / 领取奖励照样 Completed。
OFFLINE_LOG = [
    "Updating hot update files...",
    "Hot update completed successfully",
    "Detected connection with PlayTools",
    "Using platform diff resource: iOS",
    "Game is already running!",
    "StartUp Start",
    *["GameOffline"] * 7,
    "StartUp Completed",
    "Fight Start",
    "GameOffline",
    "Fight Error",
    "Infrast Start",
    "GameOffline",
    "GameOffline",
    "Infrast Error",
    "Recruit Start",
    *["GameOffline"] * 4,
    "Recruit Error",
    "Mall Start",
    "GameOffline",
    "GameOffline",
    "Mall Completed",
    "Award Start",
    *["GameOffline"] * 5,
    "Award Completed",
    "Custom Start",
    "Custom Error",
    "AllTasksCompleted",
    "Summary",
    "----------------------------------------",
    "Error: Some error occurred during running task!",
    "[启动国服] 08:01:10 - 08:01:45 (35s) Completed",
    "----------------------------------------",
    "[刷理智] 08:01:45 - 08:02:06 (20s) Error",
    "----------------------------------------",
    "[基建换班] 08:02:07 - 08:02:14 (7s) Error",
    "----------------------------------------",
    "[公开招募] 08:02:15 - 08:02:28 (12s) Error",
    "----------------------------------------",
    "[信用商店] 08:02:29 - 08:02:34 (4s) Completed",
    "----------------------------------------",
    "[领取奖励] 08:02:34 - 08:02:44 (9s) Completed",
    "----------------------------------------",
    "[返回主界面] 08:02:44 - 08:02:59 (14s) Error",
]
OFFLINE_FALLBACK_LOG = [
    "Game is already running!",
    "StartUp Start",
    *["GameOffline"] * 7,
    "StartUp Completed",
    "Fight Start",
    "GameOffline",
    "Fight Error",
    "Custom Start",
    "Custom Error",
    "AllTasksCompleted",
    "Summary",
    "----------------------------------------",
    "Error: Some error occurred during running task!",
    "[启动国服] 08:03:02 - 08:03:30 (28s) Completed",
    "----------------------------------------",
    "[刷理智·续] 08:03:31 - 08:03:52 (21s) Error",
    "----------------------------------------",
    "[返回主界面] 08:03:53 - 08:04:09 (15s) Error",
]
HEALTHY_LOG = [
    "StartUp Start",
    "StartUp Completed",
    "Fight Start",
    "Fight TL-7 2 times, drops:",
    "Fight Completed",
    "Mall Start",
    "Mall Completed",
    "Custom Start",
    "Custom Completed",
    "Summary",
    "[启动国服] 08:31:10 - 08:31:45 (35s) Completed",
    "[刷理智] 08:31:45 - 08:36:06 (4m 21s) Completed",
    "[信用商店] 08:36:29 - 08:36:34 (5s) Completed",
    "[返回主界面] 08:36:44 - 08:36:59 (15s) Completed",
]


class GameOfflineTests(unittest.TestCase):
    def test_the_2026_11_09_morning_never_logged_in(self) -> None:
        self.assertTrue(maa_daily.never_logged_in(OFFLINE_LOG))
        self.assertTrue(maa_daily.never_logged_in(OFFLINE_FALLBACK_LOG))
        # 它不是连接失败：MaaTools 连着、截图也有。
        self.assertEqual(maa_daily.connect_failed(OFFLINE_LOG, 1), "")

    def test_a_reconnect_that_worked_is_not_never_logged_in(self) -> None:
        # StartUp 撞过弹窗、点确认后登录上了，后面的任务正常跑 → 不重开。
        lines = ["StartUp Start", "GameOffline", "StartUp Completed", "Fight Start", "Fight Completed"]
        self.assertFalse(maa_daily.never_logged_in(lines))

    def test_offline_after_real_progress_is_never_a_restart(self) -> None:
        # 安全闸门：哪怕两段都撞上弹窗，只要日志里有一批作战就不整场重跑。
        lines = ["StartUp Start", "GameOffline", "StartUp Completed", "Fight Start",
                 "Fight TL-7 1 times, drops:", "GameOffline", "Fight Error"]
        self.assertFalse(maa_daily.never_logged_in(lines))
        for extra in ("EnterFacility Mfg 1", "Recruited 2 times", "RecruitTagsRefreshed: 1 times"):
            with self.subTest(extra=extra):
                self.assertFalse(maa_daily.never_logged_in(OFFLINE_LOG[:20] + [extra] + OFFLINE_LOG[20:]))

    def test_offline_mid_run_only_turns_that_task_red(self) -> None:
        lines = ["StartUp Start", "StartUp Completed", "Mall Start", "GameOffline", "Mall Completed",
                 "Summary", "[启动国服] 08:01:10 - 08:01:45 (35s) Completed",
                 "[信用商店] 08:02:29 - 08:02:34 (4s) Completed"]
        self.assertFalse(maa_daily.never_logged_in(lines))
        self.assertEqual(maa_daily.offline_tasks(lines), {"Mall"})

    def test_offline_tasks_pair_fight_blocks_with_the_summary(self) -> None:
        self.assertEqual(maa_daily.offline_tasks(OFFLINE_FALLBACK_LOG), {"Fight2"})
        self.assertEqual(
            maa_daily.offline_tasks(OFFLINE_LOG), {"Fight", "Infrast", "Recruit", "Mall", "Award"}
        )

    def test_without_a_summary_only_unambiguous_tasks_are_named(self) -> None:
        lines = [line for line in OFFLINE_LOG if not line.startswith("[")]
        self.assertEqual(maa_daily.offline_tasks(lines), {"Infrast", "Recruit", "Mall", "Award"})

    def test_the_summary_no_longer_reports_fake_completions(self) -> None:
        plan = maa_common.normalize_plan({"stage": "TL-7"})
        summary = maa_daily.extract_summary(OFFLINE_LOG, [], plan=plan, ok=False)
        self.assertIn("🚀 登录与首登领取：❌ 未完成（没登录上，获取网络配置失败）", summary)
        self.assertIn("🛒 信用商店：❌ 未完成（游戏掉线）", summary)
        self.assertIn("🎁 领取奖励：❌ 未完成（游戏掉线）", summary)
        self.assertNotIn("✅ 完成", summary)
        progress = maa_daily.progress_content(OFFLINE_LOG, plan=plan, final="❌ 结束")
        self.assertIn("❌ 🛒 信用商店：未完成（游戏掉线）", progress)
        self.assertNotIn("✅", progress.split("\n", 1)[1])

    def test_a_healthy_run_is_untouched(self) -> None:
        self.assertFalse(maa_daily.never_logged_in(HEALTHY_LOG))
        self.assertEqual(maa_daily.offline_tasks(HEALTHY_LOG), set())

    def test_retry_delays_fall_back_and_extend(self) -> None:
        self.assertEqual(maa_daily.offline_retry_delays({}), [120, 300])
        for bad in ("120", [], ["x"], [True]):
            with self.subTest(bad=bad):
                self.assertEqual(
                    maa_daily.offline_retry_delays(cast(maa_common.Config, {"offline_retry_delays": bad})),
                    [120, 300],
                )
        self.assertEqual(
            maa_daily.offline_retry_delays(cast(maa_common.Config, {"offline_retry_delays": [30, -5]})),
            [30, 0],
        )

    def test_the_report_note_says_what_happened(self) -> None:
        def note(**kwargs: Any) -> str:
            payload = maa_daily.report_payload(
                ok=False, phase="am", plan=maa_common.normalize_plan({"stage": "TL-7"}),
                duration=900, summary="", screenshot_ok=True, screenshot_error="",
                cleanup_errors=[], home_verified=True, **kwargs,
            )
            return next(f for f in payload["embeds"][0]["fields"] if f["name"] == "备注")["value"]

        self.assertIn("重启游戏 1 次后登录成功", note(offline_retries=1))
        self.assertIn("重启游戏 2 次都没恢复", note(offline_retries=2, offline_gave_up=True))

    def test_the_probe_never_raises(self) -> None:
        with patch.object(urllib.request.OpenerDirector, "open", side_effect=OSError("no route")):
            self.assertIn("连不上（OSError", maa_daily.conf_probe())


class OfflineRetryTests(unittest.TestCase):
    def _resilient(self, attempts: list[tuple[int, list[str], list[str]]], config: dict[str, Any]):
        with tempfile.TemporaryDirectory() as raw:
            log_path = Path(raw) / "run.log"
            with (
                patch.object(maa_daily, "run_maa", side_effect=attempts) as runner,
                patch.object(maa_daily.time, "sleep") as sleep,
                patch.object(maa_daily, "conf_probe", return_value="连通性探测：桩") as probe,
                patch.object(maa_playcover, "restart_game", return_value=[]) as restart,
                patch.object(maa_playcover, "settle_game_window", return_value="") as settle,
                patch.object(maa_playcover, "wait_for_game"),
            ):
                result = maa_daily.run_maa_resilient(
                    cast(maa_common.Config, {"maa_run_timeout": 3000, **config}),
                    log_path, "token", "1", "2",
                    maa_common.normalize_plan({"stage": "TL-7"}),
                )
            self.runner, self.sleep, self.probe = runner, sleep, probe
            self.restart, self.settle = restart, settle
            self.log_text = log_path.read_text(encoding="utf-8") if log_path.exists() else ""
        return result

    def test_restart_then_the_second_attempt_alone_stands(self) -> None:
        code, out, err, retries, offline = self._resilient(
            [(1, OFFLINE_LOG, []), (0, HEALTHY_LOG, [])], {}
        )
        self.assertEqual((code, retries, offline), (0, 0, 1))
        # 死掉那一趟的输出不交回去：它的「[信用商店] … Completed」是假的。
        self.assertEqual(out, HEALTHY_LOG)
        self.assertNotIn("GameOffline", err)
        self.assertIn("重跑第 1 趟", "".join(err))
        self.sleep.assert_called_once_with(120)
        self.restart.assert_called_once()
        # 重启后摆窗，但摆窗自己不再重启一次。
        self.assertFalse(self.settle.call_args.kwargs.get("allow_restart", False))
        self.probe.assert_called_once()
        self.assertIn("连通性探测：桩", self.log_text)
        self.assertTrue(self.runner.call_args_list[1].kwargs["append"])
        # 下一趟的进度消息不能带着上一趟的假 Completed。
        self.assertNotIn("Mall Completed", self.runner.call_args_list[1].kwargs["carry_lines"])

    def test_gives_up_at_the_limit_and_says_so(self) -> None:
        code, _out, err, _retries, offline = self._resilient([(1, OFFLINE_LOG, [])] * 3, {})
        self.assertEqual((code, offline), (1, 2))
        self.assertEqual(self.runner.call_count, 3)
        self.assertEqual([c.args[0] for c in self.sleep.call_args_list], [120, 300])
        self.assertIn(f"重启游戏 2 次{maa_daily.OFFLINE_GAVE_UP}", "".join(err))

    def test_the_last_delay_repeats_and_zero_turns_it_off(self) -> None:
        self._resilient(
            [(1, OFFLINE_LOG, [])] * 4, {"offline_retry_limit": 3, "offline_retry_delays": [10]}
        )
        self.assertEqual([c.args[0] for c in self.sleep.call_args_list], [10, 10, 10])
        _code, _out, err, _retries, offline = self._resilient(
            [(1, OFFLINE_LOG, [])], {"offline_retry_limit": 0}
        )
        self.assertEqual(offline, 0)
        self.restart.assert_not_called()
        self.assertIn(maa_daily.OFFLINE_GAVE_UP, "".join(err))

    def test_no_restart_when_the_budget_cannot_fit_the_wait(self) -> None:
        _code, _out, err, _retries, offline = self._resilient(
            # 250 - 等 120 - 重启 90 = 40s，塞不下一趟。
            [(1, OFFLINE_LOG, [])], {"maa_run_timeout": 250}
        )
        self.assertEqual(offline, 0)
        self.restart.assert_not_called()
        self.assertIn(maa_daily.OFFLINE_GAVE_UP, "".join(err))

    def test_our_own_return_codes_and_success_are_never_restarted(self) -> None:
        for code in (0, 124, maa_daily.PROXY_BREAK_CODE, 130):
            with self.subTest(code=code):
                self._resilient([(code, OFFLINE_LOG, [])], {})
                self.restart.assert_not_called()

    def test_a_failed_restart_still_runs_the_next_attempt(self) -> None:
        with tempfile.TemporaryDirectory() as raw, (
            patch.object(maa_daily, "run_maa", side_effect=[(1, OFFLINE_LOG, []), (0, HEALTHY_LOG, [])])
        ), patch.object(maa_daily.time, "sleep"), patch.object(
            maa_daily, "conf_probe", return_value=""
        ), patch.object(maa_playcover, "restart_game", side_effect=RuntimeError("等 MaaTools 超时")):
            code, _out, err, _retries, offline = maa_daily.run_maa_resilient(
                cast(maa_common.Config, {"maa_run_timeout": 3000}), Path(raw) / "run.log",
                "token", "1", "2",
            )
        self.assertEqual((code, offline), (0, 1))
        self.assertIn("重启游戏失败：等 MaaTools 超时", "".join(err))


class OfflineExecuteTests(unittest.TestCase):
    def setUp(self) -> None:
        isolate_stage_index(self)

    def test_no_fallback_run_after_giving_up_on_the_login(self) -> None:
        at = datetime(2026, 11, 9, 8, 0, tzinfo=BEIJING)
        lock = unittest.mock.MagicMock()
        lock.__enter__.return_value = True
        lock.__exit__.return_value = False
        plan = maa_common.normalize_plan({"stage": "TL-7"})
        plan["farming_fallback_stage"] = "TL-9"
        gave_up = [f"游戏没登录上（获取网络配置失败），重启游戏 2 次{maa_daily.OFFLINE_GAVE_UP}。"]
        with tempfile.TemporaryDirectory() as raw, contextlib.ExitStack() as stack:
            def stub(target: Any, name: str, **kwargs: Any) -> unittest.mock.MagicMock:
                return stack.enter_context(patch.object(target, name, **kwargs))

            stub(maa_daily, "RUNS_DIR", new=Path(raw))
            stub(maa_daily, "now_beijing", return_value=at)
            stub(maa_daily, "load_config", return_value={"channel_id": "123", "maa_config_dir": raw})
            stub(maa_daily, "discord_token", return_value="token")
            stub(maa_daily, "load_json", return_value={})
            stub(maa_daily, "effective_plan", return_value=plan)
            stub(maa_daily, "run_lock", return_value=lock)
            stub(maa_daily, "cleanup_run_files")
            stub(maa_daily, "atomic_write_json")
            stub(maa_daily, "atomic_write_text")
            stub(maa_daily, "should_skip", return_value=False)
            stub(maa_playcover, "game_is_online", return_value=(False, ""))
            merge = stub(maa_daily, "merge_last_run")
            stub(maa_daily, "discord_request", return_value={"id": "9"})
            stub(maa_daily, "create_thread", return_value={"id": "7"})
            stub(maa_daily, "require_executable")
            stub(maa_playcover, "verify_game_installed")
            stub(maa_playcover, "launch_game")
            stub(maa_playcover, "wait_for_game")
            stub(maa_playcover, "settle_game_window", return_value="")
            stub(maa_daily, "run_maa_resilient", return_value=(1, OFFLINE_LOG, gave_up, 0, 2))
            fallback = stub(maa_daily, "_fallback_fight_run")
            stub(maa_daily, "capture_home_screenshot", return_value=(True, "", False, "识别到 0/9 个主页标识"))
            stub(maa_playcover, "close_game", return_value=[])
            report = stub(maa_daily, "send_report")
            code = maa_daily.execute("am")
        self.assertEqual(code, 1)
        fallback.assert_not_called()
        finished = merge.call_args_list[-1].args[0]
        self.assertEqual(finished["offline_retries"], 2)
        self.assertIn("没登录上", finished["summary"])
        embed = report.call_args.args[2]["embeds"][0]
        notes = next(f for f in embed["fields"] if f["name"] == "备注")["value"]
        self.assertIn("重启游戏 2 次都没恢复", notes)


class StageManagerExecuteTests(unittest.TestCase):
    """不变量 #62：拿到锁之后、开游戏之前关台前调度；成功、失败、取消都在关完游戏后还原。"""

    def setUp(self) -> None:
        isolate_stage_index(self)

    def _execute(self, launch: Any, paused: bool = True, wait: Any = None) -> tuple[Any, list[str]]:
        at = datetime(2026, 11, 9, 8, 0, tzinfo=BEIJING)
        lock = unittest.mock.MagicMock()
        lock.__enter__.return_value = True
        lock.__exit__.return_value = False
        plan = maa_common.normalize_plan({"stage": "TL-7"})
        order: list[str] = []
        with tempfile.TemporaryDirectory() as raw, contextlib.ExitStack() as stack:
            def stub(target: Any, name: str, **kwargs: Any) -> unittest.mock.MagicMock:
                return stack.enter_context(patch.object(target, name, **kwargs))

            stub(maa_daily, "RUNS_DIR", new=Path(raw))
            stub(maa_daily, "now_beijing", return_value=at)
            stub(maa_daily, "load_config", return_value={"channel_id": "123", "maa_config_dir": raw})
            stub(maa_daily, "discord_token", return_value="token")
            stub(maa_daily, "load_json", return_value={})
            stub(maa_daily, "effective_plan", return_value=plan)
            stub(maa_daily, "run_lock", return_value=lock)
            stub(maa_daily, "cleanup_run_files")
            stub(maa_daily, "atomic_write_json")
            stub(maa_daily, "atomic_write_text")
            stub(maa_daily, "should_skip", return_value=False)
            stub(maa_daily, "upstream_hard_block", return_value="")
            stub(maa_playcover, "game_is_online", return_value=(False, ""))
            stub(maa_daily, "merge_last_run")
            stub(maa_daily, "discord_request", return_value={"id": "9"})
            stub(maa_daily, "create_thread", return_value={"id": "7"})
            stub(maa_daily, "send_direct_failure")
            stub(maa_daily, "require_executable")
            stub(maa_playcover, "verify_game_installed")
            stub(maa_playcover, "pause_stage_manager",
                 side_effect=lambda _config: order.append("pause") or paused)
            stub(maa_playcover, "launch_game", side_effect=launch)
            stub(maa_playcover, "wait_for_game", side_effect=wait)
            stub(maa_playcover, "settle_game_window", return_value="")
            stub(maa_daily, "run_maa_resilient", return_value=(0, [], [], 0, 0))
            stub(maa_daily, "capture_home_screenshot", return_value=(True, "", True, ""))
            stub(maa_playcover, "close_game", side_effect=lambda _config: order.append("close") or [])
            stub(maa_playcover, "restore_stage_manager",
                 side_effect=lambda: order.append("restore") or True)
            stub(maa_daily, "send_report")
            try:
                result: Any = maa_daily.execute("am")
            except BaseException as exc:  # noqa: BLE001 — 用例要看 KeyboardInterrupt 穿出来
                result = exc
        return result, order

    def test_paused_before_launch_and_restored_after_close(self) -> None:
        _result, order = self._execute(lambda _config: None)
        self.assertEqual(order, ["pause", "close", "restore"])

    def test_restored_when_the_launch_fails(self) -> None:
        result, order = self._execute(RuntimeError("无法启动明日方舟"))
        self.assertEqual(result, 1)
        self.assertEqual(order, ["pause", "restore"])

    def test_restored_when_the_run_is_cancelled(self) -> None:
        # #64：取消不再穿出 execute()，照常收尾、返回 130。
        result, order = self._execute(lambda _config: None, wait=KeyboardInterrupt())
        self.assertEqual(result, maa_common.CANCEL_EXIT_CODE)
        self.assertEqual(order, ["pause", "close", "restore"])

    def test_nothing_to_restore_when_it_was_already_off(self) -> None:
        _result, order = self._execute(lambda _config: None, paused=False)
        self.assertEqual(order, ["pause", "close"])


class DiscordOptionalTests(unittest.TestCase):
    """不变量 #63：Discord 只是通知出口，发不出去一场照常跑完、战报照样写文件。"""

    def setUp(self) -> None:
        isolate_stage_index(self)

    def _execute(
        self,
        config: dict[str, Any],
        *,
        token: Any = None,
        request: Any = None,
        thread: Any = None,
        progress_path: Path | None = None,
        run_result: Any = (0, [], [], 0, 0),
    ) -> SimpleNamespace:
        at = datetime(2026, 11, 9, 22, 0, tzinfo=BEIJING)
        lock = unittest.mock.MagicMock()
        lock.__enter__.return_value = True
        lock.__exit__.return_value = False
        plan = maa_common.normalize_plan({"stage": "TL-7"})
        with tempfile.TemporaryDirectory() as raw, contextlib.ExitStack() as stack:
            def stub(target: Any, name: str, **kwargs: Any) -> unittest.mock.MagicMock:
                return stack.enter_context(patch.object(target, name, **kwargs))

            stub(maa_daily, "RUNS_DIR", new=Path(raw))
            stub(maa_daily, "now_beijing", return_value=at)
            stub(maa_daily, "load_config", return_value={**config, "maa_config_dir": raw})
            token_stub = stub(maa_daily, "discord_token", side_effect=token or (lambda: "token"))
            stub(maa_daily, "load_json", return_value={})
            stub(maa_daily, "effective_plan", return_value=plan)
            stub(maa_daily, "run_lock", return_value=lock)
            stub(maa_daily, "cleanup_run_files")
            stub(maa_daily, "atomic_write_text")
            stub(maa_daily, "should_skip", return_value=False)
            stub(maa_daily, "upstream_hard_block", return_value="")
            stub(maa_playcover, "game_is_online", return_value=(False, ""))
            merge = stub(maa_daily, "merge_last_run")
            discord = stub(maa_daily, "discord_request", side_effect=request or (lambda *_a, **_k: {"id": "9"}))
            create = stub(maa_daily, "create_thread", side_effect=thread or (lambda *_a, **_k: {"id": "7"}))
            upload = stub(maa_daily, "discord_upload", side_effect=OSError("网断了"))
            stub(maa_daily.subprocess, "run")
            stub(maa_daily, "require_executable")
            stub(maa_playcover, "verify_game_installed")
            launch = stub(maa_playcover, "launch_game")
            stub(maa_playcover, "wait_for_game")
            stub(maa_playcover, "settle_game_window", return_value="")
            def run_side_effect(_config: Any, log_path: Path, *_a: Any, **_k: Any) -> Any:
                log_path.write_text("StartUp Start\n", encoding="utf-8")  # 真跑过的场有日志
                return run_result

            run = stub(maa_daily, "run_maa_resilient", side_effect=run_side_effect)
            stub(maa_daily, "capture_home_screenshot", return_value=(True, "", True, ""))
            close = stub(maa_playcover, "close_game", return_value=[])
            if progress_path is not None:
                stub(maa_daily, "progress_path_for", return_value=progress_path)
            report_path = Path(raw) / "2026-11-09-pm-220000-report.json"
            code = maa_daily.execute("pm")
            report = json.loads(report_path.read_text(encoding="utf-8")) if report_path.is_file() else None
            progress_file = Path(raw) / "2026-11-09-pm-220000.progress.json"
            progress = json.loads(progress_file.read_text("utf-8")) if progress_file.is_file() else None
            index = maa_common.read_run_index(Path(raw))
        finished = merge.call_args_list[-1].args[0]
        return SimpleNamespace(
            code=code, report=report, finished=finished, merge=merge, discord=discord, progress=progress,
            create=create, upload=upload, run=run, launch=launch, close=close, token=token_stub, index=index,
        )

    def _assert_ran_through(self, result: SimpleNamespace) -> None:
        self.assertEqual(result.code, 0)
        result.launch.assert_called_once()
        result.run.assert_called_once()
        result.close.assert_called_once()
        self.assertEqual(result.finished["status"], "success")
        self.assertIsNone(result.finished["startup_error"])
        self.assertTrue(str(result.finished["report"]).endswith("2026-11-09-pm-220000-report.json"))
        self.assertIsNotNone(result.report)
        self.assertIn("完成", result.report["embeds"][0]["title"])

    def test_no_token_still_runs_and_writes_the_report_file(self) -> None:
        result = self._execute({"channel_id": "123"}, token=RuntimeError("定时任务无法读取 DISCORD_BOT_TOKEN"))
        self._assert_ran_through(result)
        result.discord.assert_not_called()
        result.create.assert_not_called()
        result.upload.assert_not_called()
        # 进度和战报都没有子区可发：thread_id / 进度消息 id 都是空串。
        self.assertEqual(result.run.call_args.args[3:5], ("", ""))

    def test_no_channel_still_runs_and_never_reads_the_token(self) -> None:
        result = self._execute({})
        self._assert_ran_through(result)
        result.token.assert_not_called()
        result.discord.assert_not_called()

    def test_every_send_raising_still_runs_and_writes_the_report_file(self) -> None:
        result = self._execute({"channel_id": "123"}, request=OSError("Discord 连不上"))
        self._assert_ran_through(result)
        result.create.assert_not_called()
        self.assertNotIn("thread_id", {k for call in result.merge.call_args_list[1:] for k in call.args[0]})

    def test_thread_creation_failing_still_runs_and_reports(self) -> None:
        result = self._execute({"channel_id": "123"}, thread=RuntimeError("HTTP 403"))
        self._assert_ran_through(result)
        self.assertEqual(result.run.call_args.args[3:5], ("", ""))
        # 子区没建成：战报照样往频道发（这里是上传失败退回纯 embed），只是不写 thread_id。
        result.upload.assert_called_once()
        posted = [call.args[2] for call in result.discord.call_args_list]
        self.assertIn("/channels/123/messages", posted)
        self.assertFalse(any("thread_id" in call.args[0] for call in result.merge.call_args_list[1:]))

    def test_a_finished_run_appends_one_index_row(self) -> None:
        """不变量 #66：跑完一场追加一行，带战报 / 进度路径和重试计数。"""
        result = self._execute({})
        self.assertEqual(len(result.index), 1)
        row = result.index[0]
        self.assertEqual(row["schema_version"], maa_common.RUN_INDEX_SCHEMA_VERSION)
        self.assertEqual(row["id"], "2026-11-09-pm-220000")
        self.assertEqual((row["kind"], row["phase"], row["stage"]), ("daily", "pm", "TL-7"))
        self.assertEqual((row["status"], row["failure"], row["skip_reason"]), ("success", None, None))
        self.assertEqual((row["retries"], row["restarts"], row["window_fixes"], row["rescue"]), (0, 0, 0, None))
        self.assertEqual(row["report"], result.finished["report"])
        self.assertTrue(row["progress"].endswith("2026-11-09-pm-220000.progress.json"))
        self.assertTrue(row["log"].endswith("2026-11-09-pm-220000.log"))
        self.assertEqual(row["duration_seconds"], 0)

    def test_a_run_that_left_no_log_writes_null_instead_of_a_dead_path(self) -> None:
        """跳过的场、开游戏前就停下的场没有日志：索引 `log` 写 null（11-21～23 晚场指向不存在的文件）。"""
        started = datetime(2026, 11, 21, 22, 0, 7, tzinfo=BEIJING)
        with tempfile.TemporaryDirectory() as raw, patch.object(maa_daily, "RUNS_DIR", Path(raw)):
            missing = Path(raw) / "2026-11-21-pm-220007.log"
            maa_daily.record_daily_run(
                phase="pm", started=started, plan=maa_common.normalize_plan({"stage": "1-7"}),
                status="skipped", log_path=missing, skip_reason="plan",
            )
            missing.write_text("StartUp Start\n", encoding="utf-8")
            maa_daily.record_daily_run(
                phase="pm", started=started, plan=maa_common.normalize_plan({"stage": "1-7"}),
                status="success", log_path=missing,
            )
            rows = maa_common.read_run_index(Path(raw))
        self.assertIsNone(rows[0]["log"])
        self.assertEqual(rows[1]["log"], str(missing))

    def test_a_failed_run_is_indexed_with_its_cause_and_counts(self) -> None:
        result = self._execute(
            {}, run_result=(1, [], ["游戏画面没拿到"], 2, 1),
        )
        self.assertEqual(result.finished["status"], "failed")
        row = result.index[-1]
        # 返回码 1 却没有一个任务块报错：定位不到就不说是哪块没做完（#76）。
        self.assertEqual((row["status"], row["failure"]), ("failed", "unknown"))
        self.assertEqual(row["evidence"], {"block": None, "line": "游戏画面没拿到", "return_code": 1})
        self.assertEqual((row["retries"], row["restarts"]), (2, 1))
        success = self._execute({}).index[-1]
        self.assertNotIn("evidence", success)
        self.assertNotIn("detail", success)

    def test_a_dead_outlet_never_patches_progress(self) -> None:
        self.assertIsNone(maa_daily.notify("", "POST", "/channels/1/messages", {}, what="x"))
        with patch.object(maa_daily, "discord_request") as request:
            self.assertIsNone(maa_daily.notify("t", "PATCH", "/channels//messages/", {}, what="x"))
            request.assert_not_called()
            request.side_effect = OSError("boom")
            self.assertIsNone(maa_daily.notify("t", "POST", "/channels/1/messages", {}, what="x"))


class CancelledRunTests(unittest.TestCase):
    """不变量 #64：`run cancel` 的 SIGINT → 关游戏、发战报、`last_run.status = cancelled`、返回 130。"""

    def setUp(self) -> None:
        isolate_stage_index(self)

    def _execute(self, **overrides: Any) -> SimpleNamespace:
        at = datetime(2026, 11, 9, 8, 0, tzinfo=BEIJING)
        lock = unittest.mock.MagicMock()
        lock.__enter__.return_value = True
        lock.__exit__.return_value = False
        plan = maa_common.normalize_plan({"stage": "TL-7"})
        plan["farming_fallback_stage"] = "TL-9"
        with tempfile.TemporaryDirectory() as raw, contextlib.ExitStack() as stack:
            def stub(target: Any, name: str, **kwargs: Any) -> unittest.mock.MagicMock:
                return stack.enter_context(patch.object(target, name, **kwargs))

            stub(maa_daily, "RUNS_DIR", new=Path(raw))
            stub(maa_daily, "now_beijing", return_value=at)
            stub(maa_daily, "load_config", return_value={"channel_id": "123", "maa_config_dir": raw})
            stub(maa_daily, "discord_token", return_value="token")
            stub(maa_daily, "load_json", return_value={})
            stub(maa_daily, "effective_plan", return_value=plan)
            stub(maa_daily, "run_lock", return_value=lock)
            stub(maa_daily, "cleanup_run_files")
            stub(maa_daily, "atomic_write_text")
            stub(maa_daily, "should_skip", return_value=False)
            stub(maa_daily, "upstream_hard_block", **overrides.get("block", {"return_value": ""}))
            stub(maa_playcover, "game_is_online", return_value=(False, ""))
            merge = stub(maa_daily, "merge_last_run")
            stub(maa_daily, "discord_request", return_value={"id": "9"})
            stub(maa_daily, "create_thread", return_value={"id": "7"})
            direct = stub(maa_daily, "send_direct_failure")
            stub(maa_daily, "require_executable")
            stub(maa_playcover, "verify_game_installed")
            stub(maa_playcover, "launch_game")
            stub(maa_playcover, "wait_for_game", **overrides.get("wait", {}))
            stub(maa_playcover, "settle_game_window", return_value="")
            stub(maa_daily, "run_maa_resilient", **overrides.get(
                "run", {"return_value": (130, DRY_FIGHT_ERROR_LOG, ["maa run 已按人工指令终止。"], 0, 0)}
            ))
            fallback = stub(maa_daily, "_fallback_fight_run")
            salvage = stub(maa_daily, "_salvage_run")
            shot = stub(maa_daily, "capture_home_screenshot", return_value=(True, "", True, ""))
            close = stub(maa_playcover, "close_game", return_value=[])
            report = stub(maa_daily, "send_report")
            code = maa_daily.execute("am")
            report_file = Path(raw) / "2026-11-09-am-080000-report.json"
            saved = json.loads(report_file.read_text("utf-8")) if report_file.is_file() else None
            progress_file = Path(raw) / "2026-11-09-am-080000.progress.json"
            progress = json.loads(progress_file.read_text("utf-8")) if progress_file.is_file() else None
            index = maa_common.read_run_index(Path(raw))
        return SimpleNamespace(
            progress=progress, index=index,
            code=code, finished=merge.call_args_list[-1].args[0], merge=merge, fallback=fallback,
            salvage=salvage, shot=shot, close=close, report=report, direct=direct, saved=saved,
        )

    def test_interrupted_maa_run_ends_cancelled_without_any_rerun(self) -> None:
        result = self._execute()
        self.assertEqual(result.code, maa_common.CANCEL_EXIT_CODE)
        self.assertEqual(result.finished["status"], "cancelled")
        self.assertEqual(result.finished["return_code"], 130)
        self.assertIn(maa_common.CANCELLED_NOTE, result.finished["summary"])
        # 停下就是停下：主关空跑也不补后备关，不截图，照常关游戏、发战报。
        result.fallback.assert_not_called()
        result.salvage.assert_not_called()
        result.shot.assert_not_called()
        result.close.assert_called_once()
        embed = result.report.call_args.args[2]["embeds"][0]
        self.assertIn("已停止", embed["title"])
        self.assertIn("已停止", result.saved["embeds"][0]["title"])

    def test_interrupt_outside_maa_run_still_closes_the_game_and_reports(self) -> None:
        result = self._execute(wait={"side_effect": KeyboardInterrupt()})
        self.assertEqual(result.code, maa_common.CANCEL_EXIT_CODE)
        self.assertEqual(result.finished["status"], "cancelled")
        self.assertIsNone(result.finished["startup_error"])
        result.close.assert_called_once()
        result.direct.assert_not_called()
        result.report.assert_called_once()

    def test_interrupt_before_the_game_opens_still_writes_cancelled(self) -> None:
        result = self._execute(block={"side_effect": KeyboardInterrupt()})
        self.assertEqual(result.code, maa_common.CANCEL_EXIT_CODE)
        self.assertEqual(result.finished["status"], "cancelled")
        result.close.assert_not_called()
        # 不变量 #66：落在主流程外的停下也补一行，而且只有一行。
        self.assertEqual([(row["status"], row["retries"]) for row in result.index], [("cancelled", None)])

    def test_every_cancel_path_indexes_exactly_one_row(self) -> None:
        for overrides in ({}, {"wait": {"side_effect": KeyboardInterrupt()}}):
            with self.subTest(overrides=list(overrides)):
                result = self._execute(**overrides)
                self.assertEqual([row["status"] for row in result.index], ["cancelled"])
                self.assertIsNone(result.index[0]["failure"])

    def test_an_upstream_block_is_indexed_as_failed(self) -> None:
        result = self._execute(block={"return_value": "钉住项被改了"})
        self.assertEqual(result.code, 1)
        self.assertEqual(
            [(row["status"], row["failure"]) for row in result.index], [("failed", "upstream")]
        )

    def test_only_the_first_interrupt_counts(self) -> None:
        import signal

        before = signal.getsignal(signal.SIGINT)
        with maa_common.interrupt_once():
            handler = signal.getsignal(signal.SIGINT)
            assert callable(handler)
            with self.assertRaises(KeyboardInterrupt):
                handler(signal.SIGINT, None)
            with contextlib.redirect_stderr(io.StringIO()):
                handler(signal.SIGINT, None)  # 第二次不再打断收尾
        self.assertIs(signal.getsignal(signal.SIGINT), before)


class RunCancelTests(unittest.TestCase):
    """不变量 #64：`run cancel` 只给核对过的日常 / 抄作业 worker 发 SIGINT。"""

    DAILY = ["/opt/homebrew/bin/python3", "/Users/x/.hermes/scripts/maa_daily.py", "now", "abc"]
    WORKER = ["/usr/bin/python3", "/Users/x/.hermes/scripts/maa_copilot_worker.py", "run-batch", "a" * 12]

    def _cancel(self, marker: Any, command: list[str] | None = None, kill: Any = None):
        with patch.object(maa_action, "run_lock_holder", return_value=marker), patch.object(
            maa_action, "_process_command", return_value=command or []
        ), patch.object(maa_action.os, "kill", side_effect=kill) as killed:
            ok, message = maa_action.dispatch(["run", "cancel"])
        return ok, message, killed

    def _assert_plain(self, message: str) -> None:
        for word in ("锁", "进程", "派发", "场次", "开跑", "token"):
            self.assertNotIn(word, message)

    def test_nothing_running(self) -> None:
        ok, message, killed = self._cancel(None)
        self.assertFalse(ok)
        self.assertIn("没有在跑", message)
        killed.assert_not_called()
        self._assert_plain(message)

    def test_other_holders_are_never_signalled(self) -> None:
        for holder in ("gui", "update", "depot"):
            with self.subTest(holder=holder):
                ok, message, killed = self._cancel(
                    {"holder": holder, "detail": "", "pid": 4242}, self.DAILY
                )
                self.assertFalse(ok)
                killed.assert_not_called()
                self._assert_plain(message)

    def test_a_reused_pid_is_never_signalled(self) -> None:
        cases = [
            ({"holder": "daily", "detail": "早", "pid": 4242}, ["/usr/bin/vim", "notes.txt"]),
            ({"holder": "daily", "detail": "早", "pid": 4242}, ["/bin/sh", "-c", "echo maa_daily.py.bak"]),
            ({"holder": "copilot", "detail": "SR-8", "pid": 4242},
             ["/usr/bin/python3", "/x/maa_copilot_worker.py", "search", "b" * 12]),
            ({"holder": "daily", "detail": "早", "pid": 4242}, []),
            ({"holder": "daily", "detail": "早", "pid": "4242"}, self.DAILY),
            ({"holder": "daily", "detail": "早", "pid": 1}, self.DAILY),
        ]
        for marker, command in cases:
            with self.subTest(command=command, pid=marker["pid"]):
                ok, message, killed = self._cancel(marker, command)
                self.assertFalse(ok)
                killed.assert_not_called()
                self._assert_plain(message)

    def test_the_daily_run_gets_sigint(self) -> None:
        import signal

        ok, message, killed = self._cancel({"holder": "daily", "detail": "早", "pid": 4242}, self.DAILY)
        self.assertTrue(ok)
        killed.assert_called_once_with(4242, signal.SIGINT)
        self.assertIn("早场日常", message)
        self.assertIn("已经打完的不受影响", message)
        self._assert_plain(message)

    def test_the_copilot_worker_gets_sigint(self) -> None:
        import signal

        ok, message, killed = self._cancel({"holder": "copilot", "detail": "SR-8", "pid": 5151}, self.WORKER)
        self.assertTrue(ok)
        killed.assert_called_once_with(5151, signal.SIGINT)
        self.assertIn("抄作业 SR-8", message)

    def test_a_run_that_just_ended(self) -> None:
        ok, message, _killed = self._cancel(
            {"holder": "daily", "detail": "晚", "pid": 4242}, self.DAILY, kill=ProcessLookupError()
        )
        self.assertFalse(ok)
        self.assertIn("刚刚结束", message)


class ProxyFailureTests(unittest.TestCase):
    def test_returned_sanity_is_not_a_drop(self) -> None:
        self.assertEqual(maa_daily._drop_pairs(PROXY_WIPEOUT_LOG), [])
        self.assertEqual(maa_daily.proxy_failures(PROXY_WIPEOUT_LOG), (3, 315, 3))
        self.assertEqual(maa_daily.fight_wiped_out(PROXY_WIPEOUT_LOG), (3, 315))

    def test_wipeout_turns_fight_red_despite_maacore_reporting_completed(self) -> None:
        plan = maa_common.normalize_plan({"stage": "TO-9"})
        summary = maa_daily.extract_summary(PROXY_WIPEOUT_LOG, [], plan=plan, ok=False)
        self.assertIn("⚔️ 刷理智：❌ 未完成", summary)
        self.assertIn("实际完成 0 次", summary)
        self.assertIn("代理指挥失误 3 批，理智已返还 ×315", summary)
        # MaaCore 汇总出来的 16 次和「掉落」都是假的，一个都不许出现在战报里。
        self.assertNotIn("16 次", summary)
        self.assertNotIn("掉落", summary)

    def test_real_drops_keep_fight_green_and_report_partial_failures(self) -> None:
        lines = [
            "Fight Start",
            "Drops: 理智 × 105",
            "Drops: 固源岩 × 8, 龙门币 × 2160",
            "Fight Completed",
        ]
        self.assertEqual(maa_daily.proxy_failures(lines), (1, 105, 0))
        self.assertEqual(maa_daily.fight_wiped_out(lines), (0, 0))
        plan = maa_common.normalize_plan({"stage": "TO-9"})
        summary = maa_daily.extract_summary(lines, [], plan=plan, ok=True)
        self.assertIn("⚔️ 刷理智：✅ 完成", summary)
        self.assertIn("代理指挥失误 1 批，理智已返还 ×105", summary)
        self.assertIn("固源岩 ×8", summary)
        self.assertNotIn("理智 ×105、", summary)

    def test_streak_resets_after_a_successful_batch(self) -> None:
        lines = [
            "Drops: 理智 × 105",
            "Drops: 理智 × 105",
            "Drops: 固源岩 × 8",
            "Drops: 理智 × 105",
        ]
        # 熔断只看末尾连续段：中间打成一批就重新计数，不因随机性误伤。
        self.assertEqual(maa_daily.proxy_failures(lines), (3, 315, 1))

    def test_healthy_run_reports_no_proxy_failure(self) -> None:
        lines = [
            "Fight Start",
            "Drops: 固源岩 × 8, 龙门币 × 2160",
            "Fight Completed",
            "total drops: 固源岩 × 8, 龙门币 × 2160",
        ]
        self.assertEqual(maa_daily.proxy_failures(lines), (0, 0, 0))
        self.assertEqual(maa_daily.fight_wiped_out(lines), (0, 0))
        self.assertEqual(
            maa_daily._drop_pairs(lines), [("固源岩", 8), ("龙门币", 2160)]
        )

    def test_summary_only_total_line_still_detects_the_refund(self) -> None:
        lines = ["Fight Completed", "total drops: 理智 × 210"]
        self.assertEqual(maa_daily.proxy_failures(lines), (1, 210, 1))

    def test_progress_hides_the_inflated_count_and_warns(self) -> None:
        progress = maa_daily.progress_content(
            PROXY_WIPEOUT_LOG, plan=maa_common.normalize_plan({"stage": "TO-9"})
        )
        self.assertIn("⚠️ 代理指挥失误 3 批，理智已返还 ×315", progress)
        self.assertNotIn("已完成作战", progress)

    def test_report_note_tells_the_user_to_refresh_the_recording(self) -> None:
        payload = maa_daily.report_payload(
            ok=False,
            phase="am",
            plan=maa_common.normalize_plan({"stage": "TO-9"}),
            duration=877,
            summary="",
            screenshot_ok=True,
            screenshot_error="",
            cleanup_errors=[],
            home_verified=True,
            proxy_batches=3,
            proxy_refunded=315,
        )
        note = next(f for f in payload["embeds"][0]["fields"] if f["name"] == "备注")
        self.assertIn("代理指挥失误 3 批", note["value"])
        self.assertIn("三星", note["value"])


class FakeMaaProcess:
    """够 run_maa 用的 Popen 替身：吐完预设日志后一直挂着，等熔断来终止。"""

    def __init__(self, stdout_text: str) -> None:
        self.stdout = io.StringIO(stdout_text)
        self.stderr = io.StringIO("")
        self.terminated = False

    def poll(self) -> int | None:
        return 0 if self.terminated else None

    def terminate(self) -> None:
        self.terminated = True

    def kill(self) -> None:
        self.terminated = True

    def wait(self, timeout: float | None = None) -> int:
        return 0


class CircuitBreakerTests(unittest.TestCase):
    def _run(self, stdout_text: str, config: maa_common.Config) -> tuple[int, list[str], list[str]]:
        process = FakeMaaProcess(stdout_text)
        with tempfile.TemporaryDirectory() as raw:
            with (
                patch.object(maa_daily.subprocess, "Popen", return_value=process),
                patch.object(maa_daily, "discord_request"),
                patch.object(maa_daily, "PROGRESS_INTERVAL_SECONDS", 0.05),
                patch.object(maa_daily, "MIN_RUN_TIMEOUT_SECONDS", 1),
                patch.object(maa_daily, "maa_subprocess_env", return_value={}),
            ):
                result = maa_daily.run_maa(
                    {"maa_run_timeout": 60, **config},
                    Path(raw) / "run.log",
                    "token",
                    "1",
                    "2",
                    maa_common.normalize_plan({"stage": "TO-9"}),
                )
        self.process = process
        return result

    def test_two_consecutive_proxy_failures_abort_the_run(self) -> None:
        code, _out, err = self._run(
            "Fight Start\nDrops: 理智 × 105\nDrops: 理智 × 105\n",
            {"proxy_failure_limit": 2},
        )
        self.assertEqual(code, maa_daily.PROXY_BREAK_CODE)
        self.assertTrue(self.process.terminated)
        self.assertIn("连续 2 批代理指挥失误", err[-1])

    def test_a_single_failure_does_not_trip_the_breaker(self) -> None:
        # 只有一批失误时不该中止；用 1 秒超时让这一趟自然收尾。
        code, _out, err = self._run(
            "Fight Start\nDrops: 理智 × 105\nDrops: 固源岩 × 8\n",
            {"proxy_failure_limit": 2, "maa_run_timeout": 1},
        )
        self.assertEqual(code, 124)
        self.assertNotIn("代理指挥失误", "".join(err))

    def test_breaker_can_be_disabled(self) -> None:
        code, _out, err = self._run(
            "Drops: 理智 × 105\nDrops: 理智 × 105\nDrops: 理智 × 105\n",
            {"proxy_failure_limit": 0, "maa_run_timeout": 1},
        )
        self.assertEqual(code, 124)
        self.assertNotIn("代理指挥失误", "".join(err))


class SalvageTests(unittest.TestCase):
    def test_salvage_plan_drops_fight_and_keeps_the_rest(self) -> None:
        plan = maa_common.normalize_plan({"stage": "TO-9"})
        retry = maa_daily.salvage_plan(plan)
        assert retry is not None
        self.assertFalse(retry["tasks"]["fight"])
        self.assertTrue(retry["tasks"]["infrast"])
        self.assertNotIn("Fight", maa_daily.render_daily_toml(retry, {}))
        self.assertIn("基建换班", maa_daily.render_daily_toml(retry, {}))
        # 原计划必须原封不动，它还要进快照和战报。
        self.assertTrue(plan["tasks"]["fight"])

    def test_salvage_plan_is_none_when_only_fight_was_enabled(self) -> None:
        plan = maa_common.normalize_plan({"stage": "TO-9"})
        plan["tasks"] = {
            "fight": True,
            "infrast": False,
            "recruit": False,
            "mall": False,
            "award": False,
        }
        self.assertIsNone(maa_daily.salvage_plan(plan))

    def test_salvage_is_skipped_when_the_time_budget_is_spent(self) -> None:
        with patch.object(maa_daily, "run_maa") as runner:
            code, out, err = maa_daily._salvage_run(
                config={"maa_run_timeout": 3000},
                plan=maa_common.normalize_plan({"stage": "TO-9"}),
                task_path=Path("/nonexistent/daily.toml"),
                log_path=Path("/nonexistent/salvage.log"),
                token="t",
                thread_id="1",
                progress_message_id="2",
                carry_lines=[],
                elapsed=2900,
            )
        runner.assert_not_called()
        self.assertIsNone(code)
        self.assertIn("跳过补跑", err[0])

    def test_salvage_can_be_turned_off(self) -> None:
        with patch.object(maa_daily, "run_maa") as runner:
            code, _out, err = maa_daily._salvage_run(
                config={"proxy_failure_salvage": False},
                plan=maa_common.normalize_plan({"stage": "TO-9"}),
                task_path=Path("/nonexistent/daily.toml"),
                log_path=Path("/nonexistent/salvage.log"),
                token="t",
                thread_id="1",
                progress_message_id="2",
                carry_lines=[],
                elapsed=0,
            )
        runner.assert_not_called()
        self.assertIsNone(code)
        self.assertEqual(err, [])

    def test_salvage_reruns_the_remaining_chain_within_the_leftover_budget(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            task_path = Path(raw) / "daily.toml"
            with patch.object(
                maa_daily, "run_maa", return_value=(0, ["Infrast Completed"], [])
            ) as runner:
                code, out, err = maa_daily._salvage_run(
                    config={"maa_run_timeout": 3000},
                    plan=maa_common.normalize_plan({"stage": "TO-9"}),
                    task_path=task_path,
                    log_path=Path(raw) / "salvage.log",
                    token="t",
                    thread_id="1",
                    progress_message_id="2",
                    carry_lines=["Fight Start"],
                    elapsed=600,
                )
            self.assertEqual(code, 0)
            self.assertEqual(out, ["Infrast Completed"])
            self.assertIn("已补跑剩余任务", err[0])
            self.assertEqual(runner.call_args.kwargs["timeout"], 2400)
            self.assertEqual(runner.call_args.kwargs["carry_lines"], ["Fight Start"])
            # 补跑用的 daily.toml 必须已经落盘，且不含 Fight。
            self.assertNotIn("Fight", task_path.read_text(encoding="utf-8"))


    def test_summary_merges_the_break_and_the_salvage_run(self) -> None:
        broken = [
            "StartUp Completed",
            "Fight Start",
            "Current sanity: 115/207",
            "Drops: 理智 × 105",
            "Current sanity: 116/207",
            "Drops: 理智 × 105",
        ]
        salvaged = [
            "StartUp Completed",
            "Infrast Start",
            "EnterFacility Mfg #0",
            "Infrast Completed",
            "Recruit Start",
            "Recruited 4 times",
            "Recruit Completed",
            "Mall Completed",
            "Award Completed",
            "Custom Completed",
        ]
        summary = maa_daily.extract_summary(
            broken + salvaged,
            [],
            plan=maa_common.normalize_plan({"stage": "TO-9"}),
            ok=False,
            home_verified=True,
        )
        # 刷理智照旧翻红，但补跑回来的四件事必须记成完成。
        self.assertIn("⚔️ 刷理智：❌ 未完成", summary)
        self.assertIn("代理指挥失误 2 批，理智已返还 ×210", summary)
        self.assertIn("🏭 基建换班：✅ 完成", summary)
        self.assertIn("🎫 公开招募：✅ 完成（招募 4 次）", summary)
        self.assertIn("🛒 信用商店：✅ 完成", summary)
        self.assertIn("🎁 领取奖励：✅ 完成", summary)
        self.assertIn("🏠 返回主界面：✅ 完成", summary)


# 2026-09-09 08:02 早场的真实汇总段：SR-8 代理指挥未解锁，Fight 一颗理智没花就 Error，
# MaaCore 接着把其余链条跑完了。`farming_fallback_stage = SR-7` 躺在计划里没人用。
DRY_FIGHT_ERROR_LOG = [
    "StartUp Completed",
    "Fight Start",
    "Current sanity: 116/207",
    "Mission started (1 times, use 25 sanity)",
    "Drops: 初级作战记录 × 9, 合成玉 × 320, 声望 × 240, 理智 × 1, 龙门币 × 240",
    "Fight Completed",
    "Fight Start",
    "Fight Error",
    "Infrast Completed",
    "Recruit Completed",
    "Mall Completed",
    "Award Completed",
    "Custom Completed",
    "[启动国服] 08:01:08 - 08:01:39 (30s) Completed",
    "[每日剿灭] 08:01:39 - 08:02:06 (26s) Completed",
    "Fight 拉特兰 1 times, drops:",
    "1. 初级作战记录 × 9, 合成玉 × 320, 声望 × 240, 理智 × 1, 龙门币 × 240",
    "[刷理智] 08:02:07 - 08:03:03 (56s) Error",
    "[基建换班] 08:03:04 - 08:11:05 (8m 1s) Completed",
    "[公开招募] 08:11:06 - 08:12:01 (55s) Completed",
    "[信用商店] 08:12:02 - 08:13:53 (1m 51s) Completed",
    "[领取奖励] 08:13:54 - 08:14:28 (34s) Completed",
    "[返回主界面] 08:14:29 - 08:14:29 (0s) Completed",
    "Error: Some error occurred during running task!",
]


class FightFallbackTests(unittest.TestCase):
    """主关空跑失败 → 改刷后备关（2026-09-09 早场 SR-8 的教训）。"""

    def _plan(self, **extra):
        return maa_common.normalize_plan({
            "stage": "SR-8", "farming_fallback_stage": "SR-7", "stage_source": "auto", **extra,
        })

    def test_the_real_morning_log_reads_as_a_dry_failure(self) -> None:
        self.assertTrue(maa_daily.fight_failed_dry(DRY_FIGHT_ERROR_LOG))

    def test_a_failure_after_real_battles_is_not_dry(self) -> None:
        lines = list(DRY_FIGHT_ERROR_LOG)
        idx = lines.index("[刷理智] 08:02:07 - 08:03:03 (56s) Error")
        lines[idx + 1:idx + 1] = ["Fight SR-8 2 times, drops:", "1. 龙门币 × 400"]
        self.assertFalse(maa_daily.fight_failed_dry(lines))

    def test_a_completed_fight_or_a_second_block_is_not_dry(self) -> None:
        completed = [line.replace("(56s) Error", "(5m) Completed") for line in DRY_FIGHT_ERROR_LOG]
        self.assertFalse(maa_daily.fight_failed_dry(completed))
        with_second = DRY_FIGHT_ERROR_LOG + ["[刷理智·续] 08:20 - 08:30 Completed"]
        self.assertFalse(maa_daily.fight_failed_dry(with_second))
        self.assertFalse(maa_daily.fight_failed_dry(["StartUp Completed"]))

    def test_the_fallback_plan_keeps_only_the_fight_on_the_spare_stage(self) -> None:
        plan = self._plan()
        retry = maa_daily.fallback_fight_plan(plan)
        assert retry is not None
        self.assertEqual(retry["stage"], "SR-7")
        self.assertTrue(retry["tasks"]["fight"])
        for key in ("infrast", "recruit", "mall", "award"):
            self.assertFalse(retry["tasks"][key])
        self.assertFalse(retry["annihilation"])
        toml = maa_daily.render_daily_toml(retry, {})
        self.assertIn('name = "刷理智·续"', toml)
        self.assertIn('stage = "SR-7"', toml)
        self.assertNotIn('name = "刷理智"\n', toml)
        self.assertNotIn("每日剿灭", toml)
        self.assertNotIn("drops", toml)
        self.assertNotIn("基建换班", toml)
        # 原计划原封不动：它还要进快照和战报。
        self.assertEqual(plan["stage"], "SR-8")
        self.assertTrue(plan["tasks"]["infrast"])

    def test_no_fallback_without_a_distinct_spare_stage(self) -> None:
        self.assertIsNone(maa_daily.fallback_fight_plan(self._plan(farming_fallback_stage="")))
        self.assertIsNone(maa_daily.fallback_fight_plan(self._plan(farming_fallback_stage="SR-8")))
        let_way = self._plan()
        let_way["farming"] = False  # 理智让路那一场本来就没有刷理智
        self.assertIsNone(maa_daily.fallback_fight_plan(let_way))
        off = self._plan()
        off["tasks"]["fight"] = False
        self.assertIsNone(maa_daily.fallback_fight_plan(off))

    def test_the_fallback_run_respects_the_switch_and_the_budget(self) -> None:
        cases: tuple[tuple[maa_common.Config, int, str], ...] = (
            ({"fight_fallback_on_error": False}, 0, ""),
            ({"maa_run_timeout": 3000}, 2900, "跳过后备关补跑"),
        )
        for config, elapsed, note in cases:
            with self.subTest(config=config), patch.object(maa_daily, "run_maa") as runner:
                code, _out, err = maa_daily._fallback_fight_run(
                    config=config, plan=self._plan(), task_path=Path("/nonexistent/daily.toml"),
                    log_path=Path("/nonexistent/fallback.log"), token="t", thread_id="1",
                    progress_message_id="2", carry_lines=[], elapsed=elapsed,
                )
            runner.assert_not_called()
            self.assertIsNone(code)
            if note:
                self.assertIn(note, err[0])
            else:
                self.assertEqual(err, [])

    def test_the_fallback_run_writes_the_toml_and_reuses_the_leftover_budget(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            task_path = Path(raw) / "daily.toml"
            with patch.object(
                maa_daily, "run_maa",
                return_value=(0, ["[刷理智·续] 08:20 - 08:30 Completed", "Fight SR-7 3 times, drops:"], []),
            ) as runner:
                code, out, err = maa_daily._fallback_fight_run(
                    config={"maa_run_timeout": 3000}, plan=self._plan(), task_path=task_path,
                    log_path=Path(raw) / "fallback.log", token="t", thread_id="1",
                    progress_message_id="2", carry_lines=["Fight Error"], elapsed=900,
                )
            self.assertEqual(code, 0)
            self.assertEqual(len(out), 2)
            self.assertIn("已改刷后备关 SR-7", err[0])
            self.assertEqual(runner.call_args.kwargs["timeout"], 2100)
            self.assertEqual(runner.call_args.kwargs["carry_lines"], ["Fight Error"])
            self.assertTrue(runner.call_args.args[5]["fallback_run"])
            written = task_path.read_text(encoding="utf-8")
            self.assertIn('stage = "SR-7"', written)
            self.assertNotIn("基建换班", written)

    def test_the_summary_shows_the_dry_failure_and_the_spare_stage_result(self) -> None:
        merged = DRY_FIGHT_ERROR_LOG + [
            "Fight Start",
            "Mission started (3 times, use 63 sanity)",
            "Drops: 龙门币 × 900",
            "Fight Completed",
            "[刷理智·续] 08:20:00 - 08:30:00 (10m) Completed",
            "Fight SR-7 3 times, drops:",
            "1. 龙门币 × 900",
        ]
        summary = maa_daily.extract_summary(
            merged, [], plan=self._plan(), ok=True, home_verified=True,
        )
        self.assertIn("⚔️ 刷理智：❌ 未完成（关卡 SR-8；未消耗理智，已改刷后备关 SR-7", summary)
        self.assertIn("⚔️ 刷理智·续：✅ 完成（关卡 SR-7；3 次", summary)
        # 没补跑时只说「未消耗理智」，不许假装刷了后备关。
        alone = maa_daily.extract_summary(
            DRY_FIGHT_ERROR_LOG, [], plan=self._plan(), ok=False, home_verified=True,
        )
        self.assertIn("关卡 SR-8；未消耗理智；", alone)
        self.assertNotIn("已改刷后备关", alone)


# 2026-11-24 08:00 早场的真实日志（节选自第 9 行起，一字不改）：剿灭最后一批「…理智 × 1…」带着
# 真掉落，OS-7 第一批就全返还。旧代码拿整份日志判，剿灭的掉落把「一次没打成」盖掉了：
# 索引记成 `task_failed`、没补跑；熔断也把剿灭那批算进连续失误，OS-7 只失误一批就停了。
REAL_1124_AM_LOG = [
    "StartUp Completed",
    "Fight Start",
    "Current sanity: 208/208",
    "Mission started (1 times, use 25 sanity)",
    "Drops: 初级作战记录 × 10, 合成玉 × 370, 声望 × 250, 龙门币 × 250",
    "Current sanity: 108/208",
    "Mission started (1 times, use 25 sanity)",
    "Drops: 初级作战记录 × 9, 合成玉 × 320, 声望 × 240, 理智 × 1, 龙门币 × 240",
    "Current sanity: 84/208",
    "Fight Completed",
    "Fight Start",
    "Current sanity: 84/208",
    "Mission started (4 times, use 84 sanity)",
    "PRTS error",
    "Drops: 理智 × 84",
    "FailedToReportToPenguinStats, NotThreeStars",
    "Summary",
    "----------------------------------------",
    "[启动国服] 08:01:07 - 08:01:39 (31s) Completed",
    "----------------------------------------",
    "[每日剿灭] 08:01:39 - 08:03:06 (1m 26s) Completed",
    "Fight 米诺斯 5 times, drops:",
    "1. 初级作战记录 × 10, 合成玉 × 370, 声望 × 250, 龙门币 × 250",
    "5. 初级作战记录 × 9, 合成玉 × 320, 声望 × 240, 理智 × 1, 龙门币 × 240",
    "total drops: 初级作战记录 × 49, 合成玉 × 1800, 声望 × 1240, 理智 × 1, 龙门币 × 1240",
    "----------------------------------------",
    "[刷理智] 08:03:06 - Unfinished",
    "Fight OS-7 4 times, drops:",
    "1. 理智 × 84",
    "total drops: 理智 × 84",
    "----------------------------------------",
    "[基建换班] Unstarted",
    "----------------------------------------",
    "[公开招募] Unstarted",
    "----------------------------------------",
    "[信用商店] Unstarted",
    "----------------------------------------",
    "[领取奖励] Unstarted",
    "----------------------------------------",
    "[返回主界面] Unstarted",
    "Error: Interrupted by user!",
]

# 后备关补跑那一趟：OS-9 打成了。
SPARE_WON_LOG = [
    "StartUp Completed",
    "Fight Start",
    "Mission started (6 times, use 126 sanity)",
    "Drops: 晶体元件 × 7, 龙门币 × 1260",
    "Fight Completed",
    "[启动国服] 08:20:00 - 08:20:05 (5s) Completed",
    "[刷理智·续] 08:20:05 - 08:30:00 (9m 55s) Completed",
    "Fight OS-9 12 times, drops:",
    "total drops: 晶体元件 × 7, 龙门币 × 1260",
    "[返回主界面] 08:30:00 - 08:30:01 (1s) Completed",
]

# 后备关也代理失误、照样熔断。
SPARE_WIPED_LOG = [
    "StartUp Completed",
    "Fight Start",
    "Mission started (6 times, use 126 sanity)",
    "Drops: 理智 × 126",
    "Mission started (6 times, use 126 sanity)",
    "Drops: 理智 × 126",
    "[启动国服] 08:20:00 - 08:20:05 (5s) Completed",
    "[刷理智·续] 08:20:05 - Unfinished",
    "Fight OS-9 12 times, drops:",
    "total drops: 理智 × 252",
    "[返回主界面] Unstarted",
]

SALVAGED_LOG = [
    "[启动国服] 08:10:00 - 08:10:05 (5s) Completed",
    "[基建换班] 08:10:05 - 08:17:00 (6m 55s) Completed",
    "[公开招募] 08:17:00 - 08:18:00 (1m) Completed",
    "[信用商店] 08:18:00 - 08:18:30 (30s) Completed",
    "[领取奖励] 08:18:30 - 08:19:00 (30s) Completed",
    "[返回主界面] 08:19:00 - 08:19:01 (1s) Completed",
]


class DailyExecuteHarness:
    """跑一整场 `maa_daily.execute()`：设备、锁、通知全桩掉，`run_maa_resilient()` 等直接给输出。"""

    def _plan(self, **extra: Any) -> maa_common.Plan:
        return cast(maa_common.Plan, {
            **maa_common.normalize_plan({"stage": "OS-7", "stage_source": "auto"}),
            "farming_fallback_stage": "OS-9", "annihilation": True, **extra,
        })

    def _execute(
        self,
        run_result: Any,
        *,
        salvage: Any = (0, SALVAGED_LOG, ["代理指挥失误熔断，已补跑剩余任务（不含刷理智）。"]),
        fallback: Any = (0, SPARE_WON_LOG, ["刷理智 OS-7 失败且未消耗理智，已改刷后备关 OS-9（其余任务链不重跑）。"]),
        plan: maa_common.Plan | None = None,
        record_drops: Any = None,
    ) -> SimpleNamespace:
        """`record_drops` 是 `maa_depot.record_drops` 的 side_effect；不给就当全记上了。"""
        at = datetime(2026, 11, 27, 8, 0, tzinfo=BEIJING)
        # `_execute()` 往返回的列表上 `+=`：给它副本，别把模块级的日志常量改掉。
        run_result = (run_result[0], list(run_result[1]), list(run_result[2]), *run_result[3:])
        salvage = (salvage[0], list(salvage[1]), list(salvage[2]))
        fallback = (fallback[0], list(fallback[1]), list(fallback[2]))
        lock = unittest.mock.MagicMock()
        lock.__enter__.return_value = True
        lock.__exit__.return_value = False
        order = unittest.mock.MagicMock()
        with tempfile.TemporaryDirectory() as raw, contextlib.ExitStack() as stack:
            def stub(target: Any, name: str, **kwargs: Any) -> unittest.mock.MagicMock:
                return stack.enter_context(patch.object(target, name, **kwargs))

            stub(maa_daily, "RUNS_DIR", new=Path(raw))
            stub(maa_daily, "now_beijing", return_value=at)
            stub(maa_daily, "load_config", return_value={
                "maa_config_dir": raw, "activity_stages": ["OS-9", "OS-8", "OS-7"],
            })
            stub(maa_daily, "load_json", return_value={})
            stub(maa_daily, "effective_plan", return_value=plan or self._plan())
            stub(maa_daily, "attach_annihilation", side_effect=lambda p, *_a, **_k: p)
            stub(maa_daily, "attach_sanity_yield", side_effect=lambda p, *_a, **_k: p)
            stub(maa_daily, "run_lock", return_value=lock)
            stub(maa_daily, "cleanup_run_files")
            stub(maa_daily, "atomic_write_text")
            stub(maa_daily, "should_skip", return_value=False)
            stub(maa_daily, "upstream_hard_block", return_value="")
            stub(maa_playcover, "game_is_online", return_value=(False, ""))
            merge = stub(maa_daily, "merge_last_run")
            stub(maa_daily, "require_executable")
            stub(maa_playcover, "verify_game_installed")
            stub(maa_playcover, "launch_game")
            stub(maa_playcover, "wait_for_game")
            stub(maa_playcover, "settle_game_window", return_value="")
            stub(maa_daily, "run_maa_resilient", return_value=run_result)
            order.attach_mock(stub(maa_daily, "_salvage_run", return_value=salvage), "salvage")
            order.attach_mock(stub(maa_daily, "_fallback_fight_run", return_value=fallback), "fallback")
            stub(maa_daily, "capture_home_screenshot", return_value=(True, "", True, ""))
            stub(maa_playcover, "close_game", return_value=[])
            stub(maa_daily.maa_depot, "record_drops", return_value={}, side_effect=record_drops)
            bark = stub(maa_daily.maa_notify, "notify")
            code = maa_daily.execute("am")
            report = json.loads((Path(raw) / "2026-11-27-am-080000-report.json").read_text("utf-8"))
            index = maa_common.read_run_index(Path(raw))
        notes = next(
            (f["value"] for f in report["embeds"][0]["fields"] if f["name"] == "备注"), ""
        )
        return SimpleNamespace(
            code=code, finished=merge.call_args_list[-1].args[0], notes=notes, index=index,
            calls=[call[0] for call in order.mock_calls], bark=bark.call_args_list[-1],
        )


class ProxyWipeFallbackTests(DailyExecuteHarness, unittest.TestCase):
    """不变量 #69：刷理智代理失误、一次没打成 → 同场改刷后备关；判据只按那一块自己的输出。"""

    def setUp(self) -> None:
        isolate_stage_index(self)

    # --- 判据 -----------------------------------------------------------------
    def test_the_real_1124_morning_reads_as_a_wipe_of_os7(self) -> None:
        outcomes = maa_daily.fight_outcomes(REAL_1124_AM_LOG, self._plan())
        self.assertEqual(
            [(o["stage"], o["times"], o["wiped"]) for o in outcomes], [("OS-7", 0, True)]
        )
        batches, refunded = maa_daily.wiped_out_totals(outcomes)
        self.assertEqual((batches, refunded), (1, 84))
        # 整份日志的老判据被剿灭掉落骗了——这就是记成 task_failed 的原因。
        self.assertEqual(maa_daily.fight_wiped_out(REAL_1124_AM_LOG), (0, 0))
        failure = maa_daily.daily_failure(
            startup_error="", offline_gave_up=False, connect_gave_up=False, timed_out=False,
            proxy_batches=batches, return_code=maa_daily.PROXY_BREAK_CODE, home_verified=False,
            cleanup_errors=[], inventory_error="",
        )
        self.assertEqual(failure, "proxy")
        summary = maa_daily.extract_summary(REAL_1124_AM_LOG, [], plan=self._plan(), ok=False)
        self.assertIn("⚔️ 刷理智：❌ 未完成（关卡 OS-7；实际完成 0 次", summary)
        self.assertIn("☄️ 每日剿灭：✅ 完成（合成玉 +1800）", summary)

    def test_a_mixed_batch_never_counts_toward_the_breaker(self) -> None:
        stream = REAL_1124_AM_LOG[: REAL_1124_AM_LOG.index("Summary")]
        # 剿灭那批「…理智 × 1…」带着真掉落：OS-7 只失误了一批，不该熔断。
        self.assertEqual(maa_daily.proxy_failures(stream)[2], 1)
        self.assertEqual(maa_daily.proxy_failures(stream + ["Drops: 理智 × 84"])[2], 2)

    def test_the_breaker_only_counts_the_block_being_fought(self) -> None:
        stream = REAL_1124_AM_LOG[: REAL_1124_AM_LOG.index("Summary")]
        current = maa_daily.current_fight_lines(stream)
        self.assertEqual(current[0], "Current sanity: 84/208")
        self.assertNotIn("Drops: 初级作战记录 × 10, 合成玉 × 370, 声望 × 250, 龙门币 × 250", current)
        # 剿灭末尾要是有一批只返还了理智，也不能和 OS-7 第一批连成「连续 2 批」。
        pure_tail = [
            line.replace("初级作战记录 × 9, 合成玉 × 320, 声望 × 240, 理智 × 1, 龙门币 × 240", "理智 × 1")
            for line in stream
        ]
        self.assertEqual(maa_daily.proxy_failures(pure_tail)[2], 2)
        self.assertEqual(maa_daily.proxy_failures(maa_daily.current_fight_lines(pure_tail))[2], 1)
        # 没有流式段（旧日志形状）原样返回。
        self.assertEqual(maa_daily.current_fight_lines(["Drops: 理智 × 1"]), ["Drops: 理智 × 1"])

    def test_the_same_split_feeds_the_summary_and_the_index(self) -> None:
        merged = REAL_1124_AM_LOG + SALVAGED_LOG + SPARE_WON_LOG
        outcomes = maa_daily.fight_outcomes(merged, self._plan())
        self.assertEqual(
            [(o["stage"], o["times"], o["wiped"]) for o in outcomes],
            [("OS-7", 0, True), ("OS-9", 12, False)],
        )
        summary = maa_daily.extract_summary(merged, [], plan=self._plan(), ok=False, home_verified=True)
        self.assertIn("实际完成 0 次；已改刷后备关 OS-9", summary)
        self.assertIn("⚔️ 刷理智·续：✅ 完成（关卡 OS-9；12 次", summary)
        self.assertIn("🏭 基建换班：✅ 完成", summary)

    def test_the_note_names_the_spare_stage_and_how_to_retry(self) -> None:
        outcomes = [
            {"stage": "OS-7", "times": 0, "wiped": True, "proxy_batches": 2, "refunded": 378},
            {"stage": "OS-9", "times": 12, "wiped": False, "proxy_batches": 0, "refunded": 0},
        ]
        note = maa_daily.proxy_wipe_note(outcomes, ["OS-7"])
        self.assertIn("OS-7 代理指挥失误 2 批，理智已返还 ×378，一次没打成", note)
        self.assertIn("已改刷 OS-9（12 次）", note)
        self.assertIn("OS-7 之后不再自动选", note)
        self.assertIn("在 App 里选一次 OS-7 即恢复", note)
        # 不是活动关（不会暂停）就不许说「之后不再自动选」。
        self.assertNotIn("不再自动选", maa_daily.proxy_wipe_note(outcomes, []))
        self.assertEqual(maa_daily.proxy_wipe_note([{**outcomes[1]}], ["OS-9"]), "")
        both = [outcomes[0], {**outcomes[1], "times": 0, "wiped": True, "proxy_batches": 1, "refunded": 252}]
        self.assertIn("OS-7、OS-9 之后不再自动选", maa_daily.proxy_wipe_note(both, ["OS-7", "OS-9"]))
        self.assertIn("理智留着没花", maa_daily.proxy_wipe_note(outcomes[:1], ["OS-7"]))

    # --- 一整场 ---------------------------------------------------------------
    def test_a_tripped_wipe_salvages_first_then_farms_the_spare_stage(self) -> None:
        result = self._execute(
            (maa_daily.PROXY_BREAK_CODE, REAL_1124_AM_LOG, ["连续 2 批代理指挥失误"], 0, 0)
        )
        self.assertEqual(result.calls, ["salvage", "fallback"])
        self.assertEqual(result.code, 1)  # 打空了照样判红：得让人去重录三星。
        self.assertEqual(result.finished["proxy_failure_batches"], 1)
        row = result.index[-1]
        self.assertEqual((row["status"], row["failure"]), ("failed", "proxy"))
        self.assertEqual(row["fights"], [
            {"stage": "OS-7", "times": 0, "wiped": True},
            {"stage": "OS-9", "times": 12, "wiped": False},
        ])
        self.assertIn("已改刷 OS-9（12 次）", result.notes)
        self.assertIn("OS-7 之后不再自动选", result.notes)
        title, body = result.bark.args[:2]
        self.assertIn("异常", title)
        self.assertTrue(body.startswith("OS-7 代理指挥失误"))
        self.assertIn("在 App 里选一次 OS-7 即恢复", body)
        # 这一行就是明天自动定关跳过 OS-7 的证据。
        self.assertEqual(
            set(maa_common.proxy_paused_stages(result.index, ["OS-9", "OS-7"])), {"OS-7"}
        )

    def test_a_wipe_without_the_breaker_only_farms_the_spare_stage(self) -> None:
        log = [line.replace("Unfinished", "(3m) Completed") for line in REAL_1124_AM_LOG]
        result = self._execute((0, log, [], 0, 0))
        self.assertEqual(result.calls, ["fallback"])
        self.assertEqual(result.index[-1]["fights"][1], {"stage": "OS-9", "times": 12, "wiped": False})

    def test_the_spare_stage_wiping_too_stops_there(self) -> None:
        result = self._execute(
            (maa_daily.PROXY_BREAK_CODE, REAL_1124_AM_LOG, ["连续 2 批代理指挥失误"], 0, 0),
            fallback=(maa_daily.PROXY_BREAK_CODE, SPARE_WIPED_LOG, ["连续 2 批代理指挥失误"]),
        )
        self.assertEqual(result.calls, ["salvage", "fallback"])
        self.assertEqual(
            [(f["stage"], f["wiped"]) for f in result.index[-1]["fights"]],
            [("OS-7", True), ("OS-9", True)],
        )
        self.assertIn("OS-7、OS-9 之后不再自动选", result.notes)

    def test_no_spare_stage_means_salvage_only(self) -> None:
        result = self._execute(
            (maa_daily.PROXY_BREAK_CODE, REAL_1124_AM_LOG, ["连续 2 批代理指挥失误"], 0, 0),
            plan=self._plan(farming_fallback_stage=""),
            fallback=(None, [], []),
        )
        # 没有后备关时 `_fallback_fight_run()` 自己返回 None（`fallback_fight_plan()`）。
        self.assertEqual(result.calls[0], "salvage")
        self.assertIn("理智留着没花", result.notes)

    def test_a_cancelled_salvage_never_farms_the_spare_stage(self) -> None:
        result = self._execute(
            (maa_daily.PROXY_BREAK_CODE, REAL_1124_AM_LOG, ["连续 2 批代理指挥失误"], 0, 0),
            salvage=(maa_daily.CANCEL_EXIT_CODE, [], ["maa run 已按人工指令终止。"]),
        )
        self.assertEqual(result.calls, ["salvage"])
        self.assertEqual(result.code, maa_daily.CANCEL_EXIT_CODE)


# 2026-11-20 22:00 晚场的真实日志（`runs/2026-11-20-pm.log` 第 3 行起，一字不改）：每条任务链都 Error。
# 旧索引只记 `task_failed`，看不出是登录那一步就没过、后面全跟着错。
REAL_1120_PM_LOG = [
    "Updating hot update files...",
    "Hot update completed successfully",
    "Detected connection with PlayTools",
    "Using platform diff resource: iOS",
    "Game is already running!",
    "StartUp Start",
    "StartUp Error",
    "Fight Start",
    "Fight Error",
    "Infrast Start",
    "Infrast Error",
    "Recruit Start",
    "Recruit Error",
    "Mall Start",
    "Mall Error",
    "Award Start",
    "Award Error",
    "Custom Start",
    "Custom Error",
    "AllTasksCompleted",
    "Summary",
    "----------------------------------------",
    "Error: Some error occurred during running task!",
    "[启动国服] 22:00:53 - 22:02:12 (1m 18s) Error",
    "----------------------------------------",
    "[刷理智] 22:02:13 - 22:02:17 (4s) Error",
    "----------------------------------------",
    "[基建换班] 22:02:17 - 22:02:32 (14s) Error",
    "----------------------------------------",
    "[公开招募] 22:02:33 - 22:02:47 (14s) Error",
    "----------------------------------------",
    "[信用商店] 22:02:48 - 22:03:20 (31s) Error",
    "----------------------------------------",
    "[领取奖励] 22:03:20 - 22:03:36 (15s) Error",
    "----------------------------------------",
    "[返回主界面] 22:03:36 - 22:03:50 (13s) Error",
]


class FailureEvidenceTests(DailyExecuteHarness, unittest.TestCase):
    """不变量 #76：失败的场只按能定位到的证据判，判据和证据（任务块、那一行、返回码）都进索引。"""

    def setUp(self) -> None:
        isolate_stage_index(self)

    def _verdict(self, lines: list[str], **facts: Any) -> tuple[str, dict[str, Any]]:
        base: dict[str, Any] = dict(
            startup_error="", offline_gave_up=False, connect_gave_up=False, timed_out=False,
            proxy_batches=0, return_code=1, home_verified=True, cleanup_errors=[], inventory_error="",
        )
        return maa_daily.daily_verdict(**{**base, **facts, "lines": lines})

    def test_the_real_1120_evening_names_the_login_block_first(self) -> None:
        failure, evidence = self._verdict(REAL_1120_PM_LOG)
        self.assertEqual(failure, "task_failed")
        self.assertEqual(evidence["block"], "启动国服")
        self.assertEqual(evidence["line"], "[启动国服] 22:00:53 - 22:02:12 (1m 18s) Error")
        self.assertEqual(evidence["return_code"], 1)
        self.assertEqual(
            evidence["blocks"], ["启动国服", "刷理智", "基建换班", "公开招募", "信用商店", "领取奖励", "返回主界面"]
        )
        detail = maa_daily.failure_detail(failure, evidence)
        self.assertTrue(detail.startswith("任务块没做完；任务块「启动国服」；[启动国服] 22:00:53"))
        self.assertIn("没做完的还有：刷理智、基建换班", detail)
        self.assertTrue(detail.endswith("返回码 1"))

    def test_a_block_that_completed_on_a_later_attempt_is_not_blamed(self) -> None:
        # 连接失败重开：第一趟全 Error，第二趟全做完了；只剩第二趟的 [刷理智] 报错。
        second = [line.replace(") Error", ") Completed") for line in REAL_1120_PM_LOG]
        second = [line.replace("[刷理智] 22:02:13 - 22:02:17 (4s) Completed", "[刷理智] 22:10:00 - 22:10:04 (4s) Error")
                  for line in second]
        failure, evidence = self._verdict(REAL_1120_PM_LOG + second)
        self.assertEqual((failure, evidence["block"]), ("task_failed", "刷理智"))
        self.assertEqual(evidence["blocks"], ["刷理智"])
        self.assertEqual(evidence["line"], "[刷理智] 22:02:13 - 22:02:17 (4s) Error")

    def test_unstarted_blocks_are_consequences_not_causes(self) -> None:
        # 11-24 早场熔断后：[刷理智] 没收尾，后面都没开始；没补跑（预算不够）也没打空时记在刷理智头上。
        stderr = ["连续 2 批代理指挥失误，理智全额返还、一关没打成，已中止 maa run，避免空转到超时。"]
        failure, evidence = self._verdict(REAL_1124_AM_LOG + stderr, return_code=maa_daily.PROXY_BREAK_CODE)
        self.assertEqual((failure, evidence["block"]), ("task_failed", "刷理智"))
        self.assertEqual(evidence["line"], "[刷理智] 08:03:06 - Unfinished")
        self.assertEqual(evidence["blocks"], ["刷理智"])

    def test_without_a_summary_the_stream_still_names_the_block(self) -> None:
        stream = REAL_1124_AM_LOG[: REAL_1124_AM_LOG.index("Summary")]
        self.assertEqual(maa_daily.failed_blocks(stream), [
            {"block": "Fight", "state": "Unfinished", "line": "Fight Start"},
        ])

    def test_timeout_and_game_exit_name_the_block_that_was_running(self) -> None:
        timeout_line = "maa run 超时，已终止；可能是客户端更新、登录提示或识别流程卡住。"
        failure, evidence = self._verdict(REAL_1124_AM_LOG + [timeout_line], return_code=124, timed_out=True)
        self.assertEqual((failure, evidence["block"], evidence["line"]), ("timeout", "刷理智", timeout_line))
        exited = "游戏中途退出（08:05:00 发现，旧 PID 1 / 新 PID 无），MaaCore 不会重连，已停掉 maa run。没有崩溃报告。"
        failure, evidence = self._verdict(
            REAL_1124_AM_LOG + [exited, "游戏中途退出，已重开 1 次，不再重开。"],
            return_code=maa_daily.GAME_EXITED_CODE, game_exit_gave_up=True,
        )
        self.assertEqual((failure, evidence["block"], evidence["line"]), ("game_exited", "刷理智", exited))

    def test_whole_run_causes_carry_their_own_line(self) -> None:
        cases = [
            ({"startup_error": "RuntimeError: 游戏没装"}, "startup", None, "RuntimeError: 游戏没装"),
            ({"offline_gave_up": True}, "offline", "启动国服", f"游戏没登录上（获取网络配置失败），重启游戏 2 次{maa_daily.OFFLINE_GAVE_UP}。"),
            ({"connect_gave_up": True}, "screen_lost", None, f"游戏连接失败（ScreencapFailed），重试 2 次{maa_daily.CONNECT_GAVE_UP}。"),
            ({"return_code": 0, "home_verified": False, "home_verify_detail": "识别到 1/9 个主页标识"},
             "not_home", None, "识别到 1/9 个主页标识"),
            ({"return_code": 0, "cleanup_errors": ["游戏进程没退出"]}, "cleanup", None, "游戏进程没退出"),
            ({"return_code": 0, "inventory_error": "OSError: 磁盘满了"}, "inventory", None, "OSError: 磁盘满了"),
        ]
        notes = [case[3] for case in cases[1:3]]
        for facts, cause, block, line in cases:
            with self.subTest(cause=cause):
                failure, evidence = self._verdict(notes, **facts)
                self.assertEqual((failure, evidence["block"], evidence["line"]), (cause, block, line))

    def test_a_wiped_block_is_named_with_its_refund_line(self) -> None:
        result = self._execute(
            (maa_daily.PROXY_BREAK_CODE, REAL_1124_AM_LOG, ["连续 2 批代理指挥失误"], 0, 0)
        )
        row = result.index[-1]
        self.assertEqual(row["failure"], "proxy")
        self.assertEqual(row["evidence"], {"block": "刷理智", "line": "total drops: 理智 × 84", "return_code": 0})
        self.assertEqual(row["detail"], "代理指挥失误，一次没打成；任务块「刷理智」；total drops: 理智 × 84")
        self.assertNotIn("block", row["fights"][0])  # `fights` 的字段不变

    def test_offline_after_login_turns_the_whole_run_red(self) -> None:
        """登录后撞上掉线弹窗：MaaCore 照报 Completed、返回码 0，战报那一项已经 ❌，整场也判红（#61 / #76）。"""
        stream = [
            "StartUp Start", "StartUp Completed", "Fight Start", "Fight Completed",
            "Infrast Start", "Infrast Completed", "Recruit Start", "Recruit Completed",
            "Mall Start", "GameOffline", "Mall Completed", "Award Start", "Award Completed",
            "Custom Start", "Custom Completed",
        ]
        result = self._execute(
            (0, stream + REAL_1128_AM_LOG, [], 0, 0),
            plan=self._plan(stage="OS-9", farming_fallback_stage="", annihilation=False),
        )
        self.assertEqual(result.code, 1)
        self.assertEqual(result.finished["status"], "failed")
        self.assertIn("🌟 总体：❌ 未完成", result.finished["summary"])
        self.assertIn("🛒 信用商店：❌ 未完成（游戏掉线）", result.finished["summary"])
        row = result.index[-1]
        self.assertEqual(row["failure"], "task_failed")
        self.assertEqual(row["evidence"], {
            "block": "信用商店", "line": "GameOffline", "return_code": 0, "blocks": ["信用商店"],
        })
        # 没撞上掉线的同一场照常成功。
        clean = self._execute(
            (0, [line for line in stream if line != "GameOffline"] + REAL_1128_AM_LOG, [], 0, 0),
            plan=self._plan(stage="OS-9", farming_fallback_stage="", annihilation=False),
        )
        self.assertEqual(clean.finished["status"], "success")

    def test_a_rescued_main_block_is_not_blamed_when_another_cause_fails_the_run(self) -> None:
        # 主关空跑 Error、后备关补上了（返回码 0）；整场因截图不在主页判红，不能怪到刷理智头上。
        lines = ["[启动国服] 08:00:00 - 08:00:05 (5s) Completed", "[刷理智] 08:00:05 - 08:00:09 (4s) Error"]
        failure, evidence = self._verdict(
            lines + SPARE_WON_LOG, return_code=0, home_verified=False, home_verify_detail="识别到 2/9 个主页标识",
        )
        self.assertEqual((failure, evidence["line"]), ("not_home", "识别到 2/9 个主页标识"))

    def test_a_task_failure_row_names_the_block_end_to_end(self) -> None:
        result = self._execute(
            (1, REAL_1120_PM_LOG, [], 0, 0), plan=self._plan(farming_fallback_stage=""),
            fallback=(None, [], []),
        )
        row = result.index[-1]
        self.assertEqual((row["status"], row["failure"]), ("failed", "task_failed"))
        self.assertEqual(row["evidence"]["block"], "启动国服")
        self.assertIn("任务块「启动国服」", row["detail"])


# 2026-12-01 22:00 晚场的真实日志（去掉开头的摆窗行，一字不改）：`api.maa.plus` 连不上，maa-cli
# 在热更新这一步就退出，任务一个没跑。旧代码不重试，索引记成 `task_failed`。
REAL_1201_PM_LOG = [
    "Updating hot update files...",
    "Error: Network error",
    "",
    "Caused by:",
    "    io: unexpected end of file",
]
HOT_UPDATE_OK_LOG = [
    "Updating hot update files...", "Hot update completed successfully",
    "Detected connection with PlayTools", "StartUp Start", "StartUp Completed", "Custom Completed",
]


class HotUpdateRetryTests(DailyExecuteHarness, unittest.TestCase):
    """不变量 #77：死在热更新这一步（一个任务都没开始）才重试，放弃时写清原因、单独归类。"""

    def setUp(self) -> None:
        isolate_stage_index(self)

    def _run(
        self, attempts: list[Any], config: dict[str, Any] | None = None, *, clock: list[float] | None = None,
    ) -> tuple[int, list[str], list[str]]:
        self.progress = unittest.mock.MagicMock()
        with tempfile.TemporaryDirectory() as raw, contextlib.ExitStack() as stack:
            log_path = Path(raw) / "run.log"
            self.runner = stack.enter_context(patch.object(maa_daily, "run_maa", side_effect=attempts))
            self.sleep = stack.enter_context(patch.object(maa_daily.time, "sleep"))
            if clock is not None:
                stack.enter_context(patch.object(maa_daily.time, "monotonic", side_effect=clock))
            result = maa_daily.run_past_hot_update(
                cast(maa_common.Config, config or {}), log_path, "token", "1", "2",
                maa_common.normalize_plan({"stage": "OS-9"}), timeout=3000, progress=self.progress,
            )
            self.log_text = log_path.read_text("utf-8") if log_path.exists() else ""
        return result

    # --- 判据 -----------------------------------------------------------------
    def test_the_real_1201_evening_is_recognised_with_its_cause(self) -> None:
        self.assertEqual(
            maa_daily.hot_update_failed(REAL_1201_PM_LOG, 1), "Error: Network error（io: unexpected end of file）"
        )

    def test_anything_past_the_hot_update_is_not_retried(self) -> None:
        cases = {
            "热更新已完成": (HOT_UPDATE_OK_LOG[:2] + ["Error: Network error"], 1),
            "任务开始过": (REAL_1201_PM_LOG + ["StartUp Start"], 1),
            "有收尾汇总": (REAL_1201_PM_LOG + ["[启动国服] 22:00:14 - Unfinished"], 1),
            "没到热更新": (["Error: Failed to load config"], 1),
            "返回码是 0": (REAL_1201_PM_LOG, 0),
            **{f"自己写的 {code}": (REAL_1201_PM_LOG, code) for code in maa_daily.SELF_ASSIGNED_CODES},
        }
        for name, (lines, code) in cases.items():
            with self.subTest(name):
                self.assertEqual(maa_daily.hot_update_failed(lines, code), "")

    # --- 重试 -----------------------------------------------------------------
    def test_it_waits_a_minute_and_the_next_attempt_stands(self) -> None:
        code, out, err = self._run([(1, [], REAL_1201_PM_LOG), (0, HOT_UPDATE_OK_LOG, [])])
        self.assertEqual((code, out), (0, HOT_UPDATE_OK_LOG))
        self.sleep.assert_called_once_with(60)
        self.assertEqual([call.kwargs["append"] for call in self.runner.call_args_list], [False, True])
        # 死掉那一趟的输出不交回去，只留说明；说明也写进日志。
        self.assertEqual(len(err), 1)
        self.assertIn("Error: Network error（io: unexpected end of file）", err[0])
        self.assertIn("等 60s 再试第 1 次（最多 2 次）", self.log_text)
        self.progress.note.assert_called_once_with("hot_update_retry", wait="1 分钟", n=1, limit=2)
        self.assertEqual(maa_daily.hot_update_gave_up(out + err), "")

    def test_it_gives_up_after_two_retries_and_says_why(self) -> None:
        code, out, err = self._run([(1, [], REAL_1201_PM_LOG)] * 3)
        self.assertEqual((code, self.runner.call_count, self.sleep.call_count), (1, 3, 2))
        self.assertTrue(err[-1].startswith(maa_daily.HOT_UPDATE_GAVE_UP))
        self.assertIn("重试 2 次）：Error: Network error（io: unexpected end of file）", err[-1])
        self.assertEqual(self.log_text.splitlines()[-1], err[-1])
        self.assertEqual(
            [call.args[0] for call in self.progress.note.call_args_list],
            ["hot_update_retry", "hot_update_retry", "hot_update_gave_up"],
        )
        self.assertEqual(maa_daily.hot_update_gave_up(out + err), err[-1])

    def test_retrying_can_be_turned_off_but_still_says_why(self) -> None:
        _code, _out, err = self._run([(1, [], REAL_1201_PM_LOG)], {"hot_update_retry_limit": 0})
        self.assertEqual(self.runner.call_count, 1)
        self.assertIn("重试 0 次", err[-1])

    def test_the_wait_comes_out_of_the_same_budget(self) -> None:
        self._run(
            [(1, [], REAL_1201_PM_LOG), (0, HOT_UPDATE_OK_LOG, [])], clock=[0.0, 0.0, 5.0, 65.0, 900.0]
        )
        self.assertEqual([call.kwargs["timeout"] for call in self.runner.call_args_list], [3000, 2935])

    def test_no_retry_when_the_budget_is_nearly_gone(self) -> None:
        self._run([(1, [], REAL_1201_PM_LOG)], clock=[0.0, 0.0, 2881.0])
        self.assertEqual(self.runner.call_count, 1)
        self.sleep.assert_not_called()

    def test_a_game_failure_is_passed_straight_through(self) -> None:
        self.assertEqual(self._run([(1, CONNECT_CRASH_LOG, [])]), (1, CONNECT_CRASH_LOG, []))
        self.sleep.assert_not_called()

    def test_stopping_during_the_wait_is_not_swallowed(self) -> None:
        with (
            tempfile.TemporaryDirectory() as raw,
            patch.object(maa_daily, "run_maa", return_value=(1, [], REAL_1201_PM_LOG)) as runner,
            patch.object(maa_daily.time, "sleep", side_effect=KeyboardInterrupt),
            self.assertRaises(KeyboardInterrupt),
        ):
            maa_daily.run_past_hot_update({}, Path(raw) / "run.log", "token", "1", "2", timeout=3000)
        self.assertEqual(runner.call_count, 1)

    def test_a_no_frame_run_after_a_retry_still_reopens(self) -> None:
        note = "联网更新没成（22:00:18）：Error: Network error。没有任务开始，等 60s 再试第 1 次（最多 2 次）。"
        self.assertTrue(maa_daily.never_saw_the_game([note, *NO_FRAME_LOG]))

    def test_every_maa_run_in_the_daily_chain_goes_through_it(self) -> None:
        import inspect

        for func in (maa_daily.run_maa_resilient, maa_daily._salvage_run, maa_daily._fallback_fight_run):
            with self.subTest(func=func.__name__):
                source = inspect.getsource(func)
                self.assertIn("run_past_hot_update(\n", source)
                self.assertNotIn("= run_maa(", source)

    # --- 归类和展示 -------------------------------------------------------------
    def test_a_whole_run_that_never_started_says_so_everywhere(self) -> None:
        gave_up = "联网更新一直没成（22:02:20，重试 2 次）：Error: Network error（io: unexpected end of file）"
        result = self._execute((1, [], [*REAL_1201_PM_LOG, gave_up], 0, 0))
        row = result.index[-1]
        self.assertEqual((row["status"], row["failure"]), ("failed", "hot_update"))
        self.assertEqual(row["evidence"], {"block": None, "line": gave_up, "return_code": 1})
        self.assertEqual(row["detail"], f"联网更新没成，没有开始；{gave_up}；返回码 1")
        self.assertEqual(result.calls, [])  # 不补跑、不换关
        self.assertTrue(result.bark.args[1].startswith("联网更新没成，没有开始\n"))
        self.assertTrue(result.notes.startswith("联网更新没成，没有开始"))

    def test_a_task_that_failed_first_keeps_the_blame(self) -> None:
        # 主关空跑 Error，改刷后备关那一趟才死在热更新：主因还是主关那一块。
        gave_up = "联网更新一直没成（22:20:00，重试 2 次）：Error: Network error"
        lines = ["[刷理智] 22:02:13 - 22:02:17 (4s) Error", *REAL_1201_PM_LOG, gave_up]
        self.assertEqual(maa_daily.hot_update_gave_up(lines), "")
        self.assertEqual(maa_daily.daily_failure(
            startup_error="", offline_gave_up=False, connect_gave_up=False, timed_out=False, proxy_batches=0,
            return_code=1, home_verified=True, cleanup_errors=[], inventory_error="", lines=lines,
        ), "task_failed")


# 2026-11-28 08:00 早场的真实日志（节选 Summary 段，一字不改）：游戏里全做完了，掉落里有 MaaCore
# 认不出的 `Unknown × 1` 和家具 `furni × 1`。旧代码查不到 `Unknown` 就抛，整场记成
# `failed / inventory`，化合切削液 ×27 等其余掉落也一件没记账。
REAL_1128_AM_LOG = [
    "AllTasksCompleted",
    "Summary",
    "----------------------------------------",
    "[启动国服] 08:00:11 - 08:00:42 (31s) Completed",
    "----------------------------------------",
    "[刷理智] 08:00:43 - 08:17:58 (17m 14s) Completed",
    "Fight OS-9 43 times, used 9 medicine (9 expiring), drops:",
    "1. 化合切削液 × 7, 声望 × 2268, 雪地用多功能探测器 × 189, 龙门币 × 2268",
    "2. 化合切削液 × 5, 声望 × 2016, 雪地用多功能探测器 × 168, 龙门币 × 2016",
    "3. 化合切削液 × 3, 声望 × 1764, 雪地用多功能探测器 × 147, 龙门币 × 1764",
    "4. furni × 1, 化合切削液 × 4, 声望 × 2016, 雪地用多功能探测器 × 168, 龙门币 × 2016",
    "5. Unknown × 1, 化合切削液 × 4, 声望 × 1512, 雪地用多功能探测器 × 1, 龙门币 × 1512",
    "6. 化合切削液 × 4, 声望 × 1260, 雪地用多功能探测器 × 1, 龙门币 × 1260",
    "total drops: Unknown × 1, furni × 1, 化合切削液 × 27, 声望 × 10836, 雪地用多功能探测器 × 674, 龙门币 × 10836",
    "----------------------------------------",
    "[基建换班] 08:17:58 - 08:27:24 (9m 25s) Completed",
    "----------------------------------------",
    "[公开招募] 08:27:24 - 08:27:51 (26s) Completed",
    "----------------------------------------",
    "[信用商店] 08:27:52 - 08:28:44 (52s) Completed",
    "----------------------------------------",
    "[领取奖励] 08:28:45 - 08:29:14 (29s) Completed",
    "----------------------------------------",
    "[返回主界面] 08:29:15 - 08:29:15 (0s) Completed",
]

# 真实 item_index.json 里这几样的 id；`Unknown` / `furni` 本来就不在里面。
REAL_1128_ITEM_INDEX = {
    "31053": {"name": "化合切削液"},
    "4001": {"name": "龙门币"},
    "5001": {"name": "声望"},
    "act46side_token_detector": {"name": "雪地用多功能探测器"},
}


class UnindexedDropTests(DailyExecuteHarness, unittest.TestCase):
    """不变量 #73：item_index 查不到的掉落只跳过、照记其余，不判红；名字和数量进战报和索引。"""

    def setUp(self) -> None:
        isolate_stage_index(self)

    def _run(self, record_drops: Any = None) -> SimpleNamespace:
        return self._execute(
            (0, REAL_1128_AM_LOG, [], 0, 0),
            plan=self._plan(stage="OS-9", farming_fallback_stage="", annihilation=False),
            record_drops=record_drops,
        )

    def test_the_real_1128_morning_succeeds_and_keeps_the_unknown_drop_as_evidence(self) -> None:
        real_record_drops = maa_depot.record_drops
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            maa_common.atomic_write_json(root / "item_index.json", REAL_1128_ITEM_INDEX)
            depot_path = root / "depot.json"
            result = self._run(
                lambda pairs, _config, *, at: real_record_drops(
                    pairs, {"maa_resource_dir": str(root)}, at=at, path=depot_path
                )
            )
            depot = json.loads(depot_path.read_text("utf-8"))
        self.assertEqual(result.code, 0)
        self.assertEqual(result.finished["status"], "success")
        self.assertIsNone(result.finished["inventory_error"])
        row = result.index[-1]
        self.assertEqual((row["status"], row["failure"]), ("success", None))
        self.assertEqual(row["unindexed_drops"], {"Unknown": 1})
        self.assertIn("物品表里查不到这些掉落，没记进库存估算：Unknown ×1", result.notes)
        self.assertNotIn("furni", result.notes)
        self.assertNotIn("库存增量记录失败", result.notes)
        # 其余掉落照常记账。
        self.assertEqual(depot["drops_since_snapshot"]["31053"], {"name": "化合切削液", "quantity": 27})
        self.assertEqual(depot["items"]["act46side_token_detector"]["quantity"], 674)
        self.assertEqual(set(depot["items"]), {"31053", "4001", "5001", "act46side_token_detector"})

    def test_nothing_skipped_writes_no_field_and_no_note(self) -> None:
        result = self._run()
        row = result.index[-1]
        self.assertEqual(row["status"], "success")
        self.assertNotIn("unindexed_drops", row)
        self.assertNotIn("物品表里查不到", result.notes)

    def test_a_real_bookkeeping_error_still_fails_the_run_as_inventory(self) -> None:
        result = self._run(OSError("No space left on device"))
        self.assertEqual(result.code, 1)
        row = result.index[-1]
        self.assertEqual((row["status"], row["failure"]), ("failed", "inventory"))
        self.assertNotIn("unindexed_drops", row)
        self.assertIn("库存增量记录失败：OSError: No space left on device", result.notes)


# 2026-11-23 00:49 手动场的真实日志（节选 `[刷理智]` 段，一字不改）：1-7 一共掉了 9 种。
# 旧的 `_drop_pairs()` 截到 8 种，排在最后的龙门币 ×2016 没记进库存估算、战报里也没有。
REAL_1123_NOW_FIGHT = [
    "[刷理智] 00:49:37 - 00:54:27 (4m 50s) Completed",
    "Fight 1-7 28 times, drops:",
    "1. 固源岩 × 14, 基础作战记录 × 11, 声望 × 720, 源岩 × 1, 龙门币 × 720",
    "2. 代糖 × 2, 固源岩 × 13, 基础作战记录 × 13, 声望 × 720, 源岩 × 1, 破损装置 × 1, 龙门币 × 720",
    "3. 固源岩 × 9, 基础作战记录 × 9, 声望 × 576, 异铁碎片 × 2, 酯原料 × 1, 龙门币 × 576",
    "total drops: 代糖 × 2, 固源岩 × 36, 基础作战记录 × 33, 声望 × 2016, 异铁碎片 × 2, 源岩 × 2, 破损装置 × 1, 酯原料 × 1, 龙门币 × 2016",
    "----------------------------------------",
    "[基建换班] 00:54:28 - 01:01:59 (7m 30s) Completed",
]


class AllDropsRecordedTests(unittest.TestCase):
    """一关掉落再多种也全记账：库存估算、战报、进度文件一种都不丢。"""

    def test_nine_kinds_of_drops_are_all_recorded(self) -> None:
        pairs = maa_daily._drop_pairs(REAL_1123_NOW_FIGHT)
        self.assertEqual(len(pairs), 9)
        self.assertIn(("龙门币", 2016), pairs)
        with patch.object(maa_daily.maa_depot, "record_drops", return_value={}) as record:
            self.assertEqual(maa_daily.record_farming_drops(REAL_1123_NOW_FIGHT, {}), ("", {}))
        self.assertEqual(record.call_args.args[0], pairs)
        summary = maa_daily.extract_summary(
            REAL_1123_NOW_FIGHT, [], plan=maa_common.normalize_plan({"stage": "1-7"}), ok=True
        )
        self.assertIn("酯原料 ×1、龙门币 ×2016", summary)


# Text columns copied verbatim from ocrbox output on real 1920x1080 captures.
HOME_OCR = "\n".join(
    [
        "透明信笺\t[114,111,117,33]",
        "wado\t[97,583,131,44]",
        "2026/08/03 08:09\t[1216,17,255,66]",
        "TERMINA\t[1382,163,206,47]",
        "终端\t[1384,217,50,28]",
        "理智/207\t[1239,314,120,33]",
        "SANITY\t[1238,345,108,23]",
        "SOUADS\t[1248,495,119,40]",
        "编队\t[1311,538,50,28]",
        "采购中心\t[1244,733,128,42]",
        "公开招募\t[1509,722,103,36]",
        "任务\t[1308,923,47,33]",
        "基建\t[1643,962,55,33]",
        "好友\t[608,867,30,17]",
        "档案\t[605,948,33,22]",
    ]
)


SANRIO_HOME_OCR = "\n".join(
    [
        "wado\t[97,583,131,47]",
        "FRIENDS\t[527,803,80,25]",
        "•好友\t[560,826,47,22]",
        "TTGR ARCHIKE\t[454,881,156,50]",
        "•档案\t[560,906,47,17]",
        "TERMiN\t[1375,210,215,74]",
        "理智/208\t[1191,373,106,28]",
        "•SQUADS‘\t[1230,501,145,36]",
        "•编\t[1264,546,33,22]",
        "2013天葉购中心\t[1112,603,222,66]",
        "OPERATOR：\t[1579,503,181,41]",
        "RECRUIT\t[1501,711,100,33]",
        "公开招募\t[1497,740,86,33]",
        "NSTORE\t[1210,740,140,38]",
        "MISSION\t[1272,856,103,39]",
        "BASE\t[1640,930,80,40]",
        "甚建\t[1650,975,55,30]",
        "HEADHUNT\t[1700,711,140,33]",
    ]
)


# The 任务 (mission) list page — where a broken return-to-home chain leaves us.
# It also says 好友, which is why a single marker must never be enough.
MISSION_OCR = "\n".join(
    [
        "日常任务\t[826,27,135,53]",
        "台周常任务\t[1057,24,204,60]",
        "主线任务\t[1426,33,131,36]",
        "特勤任务\t[1685,30,142,39]",
        "reauirement通关任意关卡10次\t[733,178,360,30]",
        "使用好友助战干员完成任意关卡5次\t[816,640,503,39]",
        "累计歼灭任意1000名敌兵\t[834,485,354,36]",
    ]
)


SPLASH_OCR = "\n".join(
    [
        "鹰角网络\t[691,399,235,73]",
        "HYPERGRYPH\t[736,462,142,30]",
        "健康游戏忠告：抵制不良游戏，拒绝盗版游戏。\t[114,722,1691,33]",
    ]
)


class HomeScreenshotTests(unittest.TestCase):
    """The screenshot is the deliverable, so it gets verified on its own."""

    def _verify(self, stdout: str, returncode: int = 0) -> tuple[bool | None, str]:
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            (root / "ocrbox").write_text("#!/bin/sh\n")
            shot = root / "shot.png"
            shot.write_bytes(b"\x89PNG\r\n\x1a\n")
            with patch.object(maa_daily, "SCRIPTS_DIR", root), patch.object(
                maa_daily.subprocess,
                "run",
                return_value=SimpleNamespace(returncode=returncode, stdout=stdout, stderr=""),
            ):
                return maa_daily.verify_home_screenshot(shot)

    def test_real_home_capture_is_accepted(self) -> None:
        verified, detail = self._verify(HOME_OCR)
        self.assertIs(verified, True)
        self.assertIn("终端", detail)
        self.assertIn(f"/{len(maa_daily.HOME_MARKERS)}", detail)

    def test_a_themed_home_page_is_accepted_from_its_english_labels(self) -> None:
        # 2026-11-04 三丽鸥联动主题下的真机 OCR（PlayCover，节选）：中文入口名大多读碎了，
        # 旧的 8 个词只命中 3 个，好好的主页被判红。
        verified, detail = self._verify(SANRIO_HOME_OCR)
        self.assertIs(verified, True, detail)
        self.assertIn("终端", detail)

    def test_mission_page_and_splash_are_rejected(self) -> None:
        for sample in (MISSION_OCR, SPLASH_OCR):
            verified, _ = self._verify(sample)
            self.assertIs(verified, False)

    def test_one_incidental_marker_is_not_enough(self) -> None:
        self.assertGreater(maa_daily.HOME_MARKER_MIN, 1)
        verified, detail = self._verify("使用好友助战干员完成任意关卡5次\t[0,0,1,1]")
        self.assertIs(verified, False)
        self.assertIn("好友", detail)

    def test_unreadable_ocr_never_turns_a_good_run_red(self) -> None:
        # None means "cannot tell" and must stay distinct from False.
        self.assertIsNone(self._verify("", returncode=1)[0])
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            shot = root / "shot.png"
            shot.write_bytes(b"\x89PNG\r\n\x1a\n")
            with patch.object(maa_daily, "SCRIPTS_DIR", root):
                verified, detail = maa_daily.verify_home_screenshot(shot)
            self.assertIsNone(verified)
            self.assertIn("ocrbox", detail)

    def test_capture_retries_while_the_home_page_animates_in(self) -> None:
        seen: list[str] = []

        def fake_capture(config: dict[str, object], path: Path) -> tuple[bool, str]:
            seen.append("capture")
            return True, ""

        results = [(False, "识别到 0/8 个主页标识"), (True, "识别到 8/8 个主页标识")]
        with patch.object(maa_playcover, "capture_screenshot", fake_capture), patch.object(
            maa_daily, "verify_home_screenshot", lambda path: results.pop(0)
        ), patch.object(maa_daily.time, "sleep", lambda seconds: None):
            ok, error, verified, detail = maa_daily.capture_home_screenshot(
                {"home_screenshot_attempts": 3}, Path("/tmp/shot.png")
            )
        self.assertTrue(ok)
        self.assertEqual(error, "")
        self.assertIs(verified, True)
        self.assertIn("8/8", detail)
        self.assertEqual(len(seen), 2)

    def test_capture_failure_short_circuits_without_ocr(self) -> None:
        with patch.object(
            maa_playcover, "capture_screenshot", lambda config, path: (False, "adb 挂了")
        ), patch.object(maa_daily, "verify_home_screenshot", lambda path: (True, "不该被调用")), patch.object(
            maa_daily.time, "sleep", lambda seconds: None
        ):
            ok, error, verified, _ = maa_daily.capture_home_screenshot({}, Path("/tmp/shot.png"))
        self.assertFalse(ok)
        self.assertEqual(error, "adb 挂了")
        self.assertIsNone(verified)

    def test_a_screenshot_that_is_not_home_fails_the_run(self) -> None:
        lines = ["StartUp Completed", "Award Completed", "Custom Start", "Custom Completed"]
        plan = maa_common.normalize_plan({"stage": "1-7"})
        summary = maa_daily.extract_summary(
            lines,
            [],
            plan=plan,
            ok=False,
            home_verified=False,
            home_verify_detail="识别到 0/8 个主页标识",
        )
        self.assertIn("🌟 总体：❌ 未完成", summary)
        self.assertIn("🏠 返回主界面：❌ 未完成（截图不在主页：识别到 0/8 个主页标识）", summary)
        payload = maa_daily.report_payload(
            ok=False,
            phase="am",
            plan=plan,
            duration=60,
            summary=summary,
            screenshot_ok=True,
            screenshot_error="",
            cleanup_errors=[],
            home_verified=False,
            home_verify_detail="识别到 0/8 个主页标识",
        )
        notes = [f for f in payload["embeds"][0]["fields"] if f["name"] == "备注"]
        self.assertEqual(len(notes), 1)
        self.assertIn("截图不是游戏主页", notes[0]["value"])

    def test_a_verified_home_annotates_even_when_maa_errored(self) -> None:
        # Exactly the 2026-08-03 早场 case: the chain errored, the game was home.
        lines = ["StartUp Completed", "Custom Start", "Custom Error"]
        summary = maa_daily.extract_summary(
            lines,
            [],
            plan=maa_common.normalize_plan({"stage": "1-7"}),
            ok=False,
            home_verified=True,
            home_verify_detail="识别到 8/8 个主页标识",
        )
        self.assertIn("🏠 返回主界面：❌ 未完成（截图已确认在主页）", summary)

    def test_home_gate_does_not_touch_copilot(self) -> None:
        # 抄作业 must keep using the plain capture; it never ends on the home page.
        worker = (ROOT / "scripts" / "maa_copilot_worker.py").read_text(encoding="utf-8")
        self.assertIn("maa_playcover.capture_screenshot(config, png_path)", worker)
        self.assertNotIn("capture_home_screenshot", worker)
        self.assertNotIn("verify_home_screenshot", worker)

    def test_checked_in_daily_toml_matches_the_renderer(self) -> None:
        toml = (ROOT / "config" / "maa-cli" / "tasks" / "daily.toml").read_text(encoding="utf-8")
        rendered = maa_daily.render_daily_toml(
            maa_common.normalize_plan({"stage": "1-7", "tasks": {}}),
            {"medicine_expire_days": 2, "fight_times": 2147483647, "recruit_times": 4},
        )
        # The checked-in file is the deploy seed plus explanatory comments;
        # every executable line before those comments must exactly match what
        # the runtime renderer will overwrite it with.
        self.assertTrue(toml.startswith(rendered), "daily.toml drifted from runtime renderer")

    def test_infrast_smoke_uses_the_same_safe_automatic_scheduling_policy(self) -> None:
        toml = (ROOT / "config" / "maa-cli" / "tasks" / "infrast-smoke.toml").read_text(
            encoding="utf-8"
        )
        self.assertIn("mode = 0", toml)
        self.assertIn(
            'facility = ["Mfg", "Trade", "Power", "Control", "Reception", "Office", "Dorm"]',
            toml,
        )
        self.assertIn('drones = "_NotUse"', toml)
        self.assertIn("replenish = false", toml)
        self.assertIn("dorm_trust_enabled = false", toml)
        profile = (
            ROOT / "config" / "maa-cli" / "profiles" / "default.toml"
        ).read_text(encoding="utf-8")
        self.assertIn("[resource]", profile)
        self.assertIn("user_resource = true", profile)
        override = json.loads(
            (
                ROOT
                / "config"
                / "maa-cli"
                / "resource"
                / "tasks"
                / "tasks.json"
            ).read_text(encoding="utf-8")
        )
        self.assertEqual(
            override["InfrastDormDoubleConfirmButton"]["roi"],
            [620, 430, 660, 150],
        )
        self.assertEqual(
            override["InfrastDormDoubleConfirmButton"],
            {
                "template": "PopupConfirm.png",
                "roi": [620, 430, 660, 150],
                "action": "ClickRect",
                "specificRect": [800, 450, 90, 90],
                "postDelay": 1000,
                "next": [
                    "InfrastDormConfirmButtonWait",
                    "InfrastDormDoubleConfirmButton",
                    "Stop",
                ],
            },
        )

    def test_sanrio_theme_entries_never_switch_theme_and_ship_their_templates(self) -> None:
        resource = ROOT / "config" / "maa-cli" / "resource"
        override = json.loads((resource / "tasks" / "tasks.json").read_text(encoding="utf-8"))
        deployed = set(deploy.MAA_CONFIG_RELATIVE_PATHS)
        entries = [key for key in override if key.endswith("-Entry")]
        self.assertEqual(len(entries), 9)
        self.assertNotIn("SwitchTheme", json.dumps(override))
        for entry in entries:
            name = entry.removesuffix("-Entry")
            # Upstream's day-theme template stays first.  A miss first tries to
            # dismiss the originite exchange popup, then fails loudly — never
            # upstream's SwitchTheme, which resets the user's theme.
            self.assertEqual(override[entry]["next"], [f"{name}Default", f"{name}Sanrio"])
            self.assertEqual(override[entry]["onErrorNext"], [f"{name}OriginiteExchangeCancel"])
            cancel = override[f"{name}OriginiteExchangeCancel"]
            self.assertEqual(cancel, {
                "baseTask": "OriginiteExchangeCancel",
                "next": [f"{name}Default", f"{name}Sanrio"],
            })
            sanrio = override[f"{name}Sanrio"]
            self.assertEqual(sanrio["baseTask"], f"{name}Default")
            template = Path("resource/template/UiTheme") / sanrio["template"]
            self.assertTrue((resource.parent / template).is_file(), template)
            self.assertIn(template, deployed)
            # The click stays inside the matched template, away from its edges
            # (2026-11-05: a click 10px under the Terminal template's top edge
            # hit the orundum bar and opened the originite exchange popup).
            width, height = struct.unpack(">II", (resource.parent / template).read_bytes()[16:24])
            dx, dy, w, h = sanrio["rectMove"]
            self.assertGreaterEqual(dx, width // 5, entry)
            self.assertGreaterEqual(dy, height // 5, entry)
            self.assertLessEqual(dx + w, width - width // 5, entry)
            self.assertLessEqual(dy + h, height - height // 10, entry)
        terminal_dy = override["TerminalSanrio"]["rectMove"][1]
        self.assertGreaterEqual(terminal_dy, 25)

    def test_originite_exchange_popup_is_only_ever_cancelled(self) -> None:
        override = json.loads(
            (ROOT / "config/maa-cli/resource/tasks/tasks.json").read_text(encoding="utf-8")
        )
        cancel = override["OriginiteExchangeCancel"]
        self.assertEqual(cancel["algorithm"], "OcrDetect")
        self.assertEqual(cancel["action"], "ClickRect")
        x, _y, w, _h = cancel["specificRect"]
        # The popup's ✗ half ends at x≈955 (1280×720); ✓ starts at 958.
        self.assertLessEqual(x + w, 940)
        self.assertLessEqual(cancel["maxTimes"], 3)


class LockConflictTests(unittest.TestCase):
    def setUp(self) -> None:
        isolate_stage_index(self)

    def test_conflict_is_recorded_without_overwriting_the_active_status(self) -> None:
        at = datetime(2026, 8, 8, 8, 0, tzinfo=BEIJING)
        with patch.object(maa_daily, "merge_last_run") as merge, patch.object(
            maa_daily, "discord_request"
        ) as request, patch.object(maa_daily, "append_run_index"):
            maa_daily.report_lock_conflict({}, "token", "123", "am", at)
        record = merge.call_args.args[0]
        self.assertNotIn("status", record)
        self.assertEqual(record["last_lock_conflict_phase"], "am")
        self.assertIn("run.lock", record["last_lock_conflict_reason"])
        payload = request.call_args.args[3]
        self.assertIn("未启动", payload["embeds"][0]["title"])

    def test_daily_lock_loss_reports_and_returns_failure(self) -> None:
        at = datetime(2026, 8, 8, 8, 0, tzinfo=BEIJING)
        context = unittest.mock.MagicMock()
        context.__enter__.return_value = False
        context.__exit__.return_value = False
        with patch.object(maa_daily, "now_beijing", return_value=at), patch.object(
            maa_daily, "load_config", return_value={"channel_id": "123"}
        ), patch.object(maa_daily, "discord_token", return_value="token"), patch.object(
            maa_daily, "load_json", return_value={}
        ), patch.object(
            maa_daily, "effective_plan", return_value=maa_common.normalize_plan({})
        ), patch.object(maa_daily, "run_lock", return_value=context), patch.object(
            maa_daily, "report_lock_conflict"
        ) as report:
            self.assertEqual(maa_daily.execute("am"), 1)
        report.assert_called_once_with(
            {"channel_id": "123"}, "token", "123", "am", at, unittest.mock.ANY, unittest.mock.ANY
        )


class UnstartedSessionIndexTests(unittest.TestCase):
    """不变量 #74：没开跑的日常（锁冲突、崩溃）也在场次索引里留且只留一行。"""

    AT = datetime(2026, 11, 28, 22, 0, 5, tzinfo=BEIJING)

    def setUp(self) -> None:
        isolate_stage_index(self)

    def _conflict(self, phase: maa_common.Phase, marker: dict[str, Any] | None) -> list[dict[str, Any]]:
        plan = maa_common.normalize_plan({"stage": "OS-9"})
        with patch.object(maa_daily, "merge_last_run"), patch.object(maa_daily, "discord_request"), patch.object(
            maa_daily.maa_notify, "notify"
        ), patch.object(maa_daily, "run_lock_holder", return_value=marker), patch.object(
            maa_daily, "now_beijing", return_value=self.AT
        ), patch.object(maa_daily, "append_run_index") as index:
            marks: dict[str, Any] = {}
            maa_daily.report_lock_conflict({}, "", "", phase, self.AT, plan, marks)
        self.assertTrue(marks["indexed"])
        return [call.args[1] for call in index.call_args_list]

    def test_a_lock_conflict_leaves_one_failed_row_naming_the_holder(self) -> None:
        marker = {"holder": "copilot", "detail": "OS-EX-1", "since": "2026-11-28T21:40:00+08:00", "run_id": "x"}
        rows = self._conflict("pm", marker)
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual((row["status"], row["failure"], row["phase"], row["stage"]), ("failed", "lock_conflict", "pm", "OS-9"))
        self.assertIn("抄作业", row["detail"])
        self.assertIn("21:40", row["detail"])
        self.assertEqual(row["id"], "2026-11-28-pm-220005")
        self.assertIsNone(row["progress"])

    def test_the_same_session_already_running_writes_no_second_row(self) -> None:
        marker = {"holder": "daily", "detail": "晚", "run_id": "2026-11-28-pm-220000"}
        self.assertEqual(self._conflict("pm", marker), [])
        # 手动场每次都是新的一场：别的手动场占着锁照样记一行。
        self.assertEqual(len(self._conflict("now", {"holder": "daily", "run_id": "2026-11-28-now-215900"})), 1)

    def _execute(self, *, fail_on: str, skip: bool = False) -> tuple[list[dict[str, Any]], BaseException | None]:
        lock = unittest.mock.MagicMock()
        lock.__enter__.return_value = True
        lock.__exit__.return_value = False
        caught: BaseException | None = None
        boom = RuntimeError("磁盘满了")
        with contextlib.ExitStack() as stack:
            def stub(name: str, **kwargs: Any) -> unittest.mock.MagicMock:
                if name == fail_on:
                    kwargs = {**kwargs, "side_effect": boom}
                return stack.enter_context(patch.object(maa_daily, name, **kwargs))

            stub("now_beijing", return_value=self.AT)
            stub("load_config", return_value={})
            stub("load_json", return_value={})
            stub("effective_plan", return_value=maa_common.normalize_plan({"stage": "OS-9"}))
            stub("attach_annihilation", side_effect=lambda p, *_a, **_k: p)
            stub("attach_sanity_yield", side_effect=lambda p, *_a, **_k: p)
            stub("run_lock", return_value=lock)
            stub("cleanup_run_files")
            stub("atomic_write_json")
            stub("should_skip", return_value=skip)
            stub("discord_request")
            stack.enter_context(patch.object(maa_daily.maa_notify, "notify"))
            stack.enter_context(patch.object(maa_daily.RunProgressFile, "write"))
            # 跳过那一场收尾时状态写不进去：第二次 merge_last_run 才抛。
            if fail_on == "skip_finish":
                stack.enter_context(patch.object(maa_daily, "merge_last_run", side_effect=[None, boom]))
            else:
                stub("merge_last_run")
            index = stack.enter_context(patch.object(maa_daily, "append_run_index"))
            try:
                maa_daily.execute("pm")
            except RuntimeError as exc:
                caught = exc
        return [call.args[1] for call in index.call_args_list], caught

    def test_a_crash_after_the_lock_leaves_one_crashed_row_with_the_exception(self) -> None:
        rows, caught = self._execute(fail_on="merge_last_run")
        self.assertIsNotNone(caught)  # 照样抛出去，守护进程记非零退出码
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]["status"], rows[0]["failure"]), ("failed", "crashed"))
        self.assertEqual(rows[0]["detail"], "RuntimeError: 磁盘满了")
        self.assertEqual(rows[0]["stage"], "OS-9")

    def test_a_crash_before_the_lock_still_leaves_a_row(self) -> None:
        rows, caught = self._execute(fail_on="load_config")
        self.assertIsNotNone(caught)
        self.assertEqual([(r["phase"], r["failure"], r["stage"]) for r in rows], [("pm", "crashed", "")])

    def test_a_crash_after_the_row_was_written_adds_nothing(self) -> None:
        rows, caught = self._execute(fail_on="skip_finish", skip=True)
        self.assertIsNotNone(caught)
        self.assertEqual([(r["status"], r["skip_reason"]) for r in rows], [("skipped", "plan")])

    def test_session_rows_carry_that_days_plan_card_result(self) -> None:
        plan = maa_common.normalize_plan({"stage": "OS-9"})
        with tempfile.TemporaryDirectory() as raw, patch.object(maa_common, "DAEMON_DIR", Path(raw)), patch.object(
            maa_daily, "now_beijing", return_value=self.AT
        ), patch.object(maa_daily, "append_run_index") as index:
            def row(phase: str) -> dict[str, Any]:
                maa_daily.record_daily_run(phase=phase, started=self.AT, plan=plan, status="success")
                return index.call_args.args[1]

            self.assertIsNone(row("pm")["plan_card"])  # 没有 scheduler.json（开发副本、终端）
            jobs = {"plan_card_pm": {"last_slot": "2026-11-28T21:50", "last_status": "failed"},
                    "plan_card_am": {"last_slot": "2026-11-27T07:50", "last_status": "ok"}}
            maa_common.atomic_write_json(Path(raw) / "scheduler.json", {"jobs": jobs})
            self.assertEqual(row("pm")["plan_card"], "failed")
            self.assertIsNone(row("am")["plan_card"])  # 不是当天的记录
            self.assertNotIn("plan_card", row("now"))  # 手动场没有计划卡
            (Path(raw) / "scheduler.json").write_text("{坏的", encoding="utf-8")
            self.assertIsNone(row("pm")["plan_card"])


class GameProbeTests(unittest.TestCase):
    """PLAN_NAV_GATE B: automatic phases must not steal a game in use.

    探测本身在 `maa_playcover.game_is_online`（`test_playcover.py` 里测），
    这里只测日常 `execute()` 怎么用它。
    """

    def setUp(self) -> None:
        isolate_stage_index(self)

    def _execute(self, phase: maa_common.Phase, *, online: bool, probe=None, manual=None):
        """Drive execute() far enough to observe the probe branch."""
        at = datetime(2026, 8, 8, 8, 0, tzinfo=BEIJING)
        lock = unittest.mock.MagicMock()
        lock.__enter__.return_value = True
        lock.__exit__.return_value = False
        probe = probe or unittest.mock.MagicMock(return_value=(online, "探测明细"))
        with contextlib.ExitStack() as stack:
            stack.enter_context(patch.object(maa_daily, "now_beijing", return_value=at))
            stack.enter_context(patch.object(maa_daily, "load_config", return_value={"channel_id": "123"}))
            stack.enter_context(patch.object(maa_daily, "discord_token", return_value="token"))
            stack.enter_context(patch.object(maa_daily, "load_json", return_value={}))
            stack.enter_context(patch.object(maa_daily, "effective_plan", return_value=maa_common.normalize_plan({})))
            stack.enter_context(patch.object(maa_daily, "run_lock", return_value=lock))
            stack.enter_context(patch.object(maa_daily, "cleanup_run_files"))
            stack.enter_context(patch.object(maa_daily, "atomic_write_json"))
            # 进度文件桩掉了，场次索引（#66）也别落到共享 HOME 里。
            index = stack.enter_context(patch.object(maa_daily, "append_run_index"))
            stack.enter_context(patch.object(maa_daily, "should_skip", return_value=False))
            stack.enter_context(patch.object(maa_playcover, "game_is_online", probe))
            merge = stack.enter_context(patch.object(maa_daily, "merge_last_run"))
            request = stack.enter_context(patch.object(maa_daily, "discord_request"))
            # 探测在线的汇报走 maa_common 那份通用实现（四期 1d），
            # 它的 Discord / 状态写入必须一起桩掉，否则单测会真的打网络。
            common_merge = stack.enter_context(patch.object(maa_common, "merge_last_run"))
            common_request = stack.enter_context(patch.object(maa_common, "discord_request"))
            stack.enter_context(patch.object(maa_common, "discord_token", return_value="token"))
            stack.enter_context(patch.object(maa_daily, "require_executable"))
            # 不桩它就会真去读 PlayCover 里明日方舟的安装和 MaaTools 设置。
            stack.enter_context(patch.object(maa_playcover, "verify_game_installed"))
            opened = stack.enter_context(
                patch.object(maa_playcover, "launch_game", side_effect=RuntimeError("STOP: probe passed"))
            )
            stack.enter_context(patch.object(maa_daily, "send_direct_failure"))
            stack.enter_context(patch.object(maa_daily, "manual_run_request", return_value=manual))
            code = maa_daily.execute(phase, "tok" if manual else "")
        merge.call_args_list = merge.call_args_list + common_merge.call_args_list  # pyright: ignore[reportAttributeAccessIssue]  # 合并两处桩的调用记录
        request.call_args_list = request.call_args_list + common_request.call_args_list  # pyright: ignore[reportAttributeAccessIssue]  # 合并两处桩的调用记录
        return SimpleNamespace(
            code=code, merge=merge, request=request, opened=opened, probe=probe, index=index
        )

    def test_automatic_phase_skips_loudly_when_the_emulator_is_busy(self) -> None:
        for phase in ("am", "pm"):
            with self.subTest(phase=phase):
                result = self._execute(phase, online=True)
                self.assertEqual(result.code, 0)
                result.opened.assert_not_called()

                # 护栏 4: a skip that nobody can see is a permanent silent stall.
                records = [call.args[0] for call in result.merge.call_args_list]
                skipped = [r for r in records if r.get("skip_reason") == "game_busy"]
                self.assertEqual(len(skipped), 1)
                # 跳过本身就是一场：上一场的 stage / ok 等不能留着。
                skip_call = next(
                    c for c in result.merge.call_args_list if c.args[0].get("skip_reason") == "game_busy"
                )
                self.assertTrue(skip_call.kwargs.get("new_run"))
                self.assertEqual(skipped[0]["status"], "skipped")
                self.assertEqual(skipped[0]["phase"], phase)
                self.assertEqual(skipped[0]["game_probe"], "探测明细")
                self.assertTrue(skipped[0]["finished_at"])

                payloads = [
                    call.args[3]
                    for call in result.request.call_args_list
                    if call.args[1:3] == ("POST", "/channels/123/messages")
                ]
                self.assertEqual(len(payloads), 1)
                embed = payloads[0]["embeds"][0]
                self.assertIn("已跳过", embed["title"])
                self.assertIn("判定你在玩", embed["description"])
                # The way out matters: otherwise a forgotten emulator means the
                # daily can never run again.
                self.assertIn("现在跑", embed["description"])
                # 不变量 #66：探测跳过也写一行索引。
                result.index.assert_called_once()
                row = result.index.call_args.args[1]
                self.assertEqual((row["status"], row["skip_reason"], row["phase"]), ("skipped", "game_busy", phase))

    def test_automatic_phase_runs_normally_when_the_emulator_is_offline(self) -> None:
        result = self._execute("am", online=False)
        result.probe.assert_called_once()
        result.opened.assert_called_once()

    def test_manual_run_never_defers_to_the_probe(self) -> None:
        # The single easiest thing to get backwards: "now" is the user saying
        # "run it anyway", so the probe must not even be consulted.
        result = self._execute("now", online=True)
        result.probe.assert_not_called()
        result.opened.assert_called_once()

    def test_run_start_clears_the_previous_runs_fields(self) -> None:
        result = self._execute("am", online=False)
        running = [c for c in result.merge.call_args_list if c.args[0].get("status") == "running"]
        self.assertEqual(len(running), 1)
        self.assertTrue(running[0].kwargs.get("new_run"))

    def test_run_start_exposes_this_runs_log_path(self) -> None:
        # GUI 运行中靠 last_run.log 跟 maa-cli 的阶段（DEV_GUIDE §12.3），
        # 所以开跑那一笔就要带上**本场**的日志路径，不能等收尾。
        result = self._execute("am", online=False)
        running = next(
            c.args[0] for c in result.merge.call_args_list
            if c.args[0].get("status") == "running"
        )
        log = Path(str(running["log"]))
        self.assertEqual(log.parent, maa_daily.RUNS_DIR)
        self.assertRegex(log.name, r"^\d{4}-\d{2}-\d{2}-am-\d{6}\.log$")
        self.assertEqual(log.name.removesuffix(".log"), Path(str(running["snapshot"])).stem)
        self.assertEqual(running["run_id"], log.stem)

    def test_manual_run_records_who_picked_the_stage(self) -> None:
        # 2026-11-06：GUI 派的手动场快照里写成了 discord；S1-1 同时保留 ios 来源。
        for source, expected in (("gui", "gui"), ("ios", "ios"), ("discord", "discord"), (None, "discord")):
            with self.subTest(source=source):
                request = {"token": "tok", "status": "dispatched", "stage": "TL-9"}
                if source:
                    request["source"] = source
                result = self._execute("now", online=False, manual=request)
                running = next(
                    c.args[0] for c in result.merge.call_args_list
                    if c.args[0].get("status") == "running"
                )
                self.assertEqual(running["plan"]["stage"], "TL-9")
                self.assertEqual(running["plan"]["stage_source"], expected)

    def test_only_the_cron_phases_are_probe_gated(self) -> None:
        self.assertEqual(maa_daily.AUTO_PHASES, frozenset({"am", "pm"}))
        self.assertNotIn("now", maa_daily.AUTO_PHASES)


class SessionDailyTests(unittest.TestCase):
    """四期 1a：`execute(phase)` 只吃**这一场**的覆盖，`now` 一场都不吃。"""

    def setUp(self) -> None:
        isolate_stage_index(self)
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        root = Path(self._tmp.name)
        self.defaults = root / "defaults.json"
        self.plan_path = root / "plan.json"
        self.skip_log = root / "skip_log.jsonl"
        skip_log_patch = patch.object(maa_common, "SKIP_LOG_PATH", self.skip_log)
        skip_log_patch.start()
        self.addCleanup(skip_log_patch.stop)
        maa_common.atomic_write_json(self.defaults, {"stage": "1-7"})
        maa_common.atomic_write_json(
            self.plan_path,
            {
                "date": datetime(2026, 8, 8, tzinfo=BEIJING).date().isoformat(),
                "sessions": {"am": {"stage": "CE-6", "skip": True}},
            },
        )

    def _execute(self, phase: maa_common.Phase):
        at = datetime(2026, 8, 8, 8, 0, tzinfo=BEIJING)
        lock = unittest.mock.MagicMock()
        lock.__enter__.return_value = True
        lock.__exit__.return_value = False
        with patch.object(maa_daily, "now_beijing", return_value=at), patch.object(
            maa_daily, "load_config", return_value={"channel_id": "123"}
        ), patch.object(maa_daily, "discord_token", return_value="token"), patch.object(
            maa_daily, "load_json", return_value={}
        ), patch.object(maa_common, "DEFAULTS_PATH", self.defaults), patch.object(
            maa_common, "PLAN_PATH", self.plan_path
        ), patch.object(maa_daily, "run_lock", return_value=lock), patch.object(
            maa_daily, "cleanup_run_files"
        ), patch.object(maa_daily, "atomic_write_json") as snapshot, patch.object(
            maa_daily, "append_run_index"
        ) as index, patch.object(
            maa_playcover, "game_is_online", return_value=(False, "离线")
        ), patch.object(maa_daily, "merge_last_run"), patch.object(
            maa_daily, "discord_request"
        ) as request, patch.object(maa_daily, "require_executable"), patch.object(
            maa_playcover, "verify_game_installed"
        ), patch.object(
            maa_playcover, "launch_game", side_effect=RuntimeError("STOP: 已越过跳过闸门")
        ) as opened, patch.object(maa_daily, "send_direct_failure"):
            code = maa_daily.execute(phase)
        return SimpleNamespace(
            code=code, opened=opened, request=request, snapshot=snapshot, index=index
        )

    def test_a_skipped_morning_does_not_silence_the_evening_or_a_manual_run(self) -> None:
        morning = self._execute("am")
        morning.opened.assert_not_called()
        titles = [
            call.args[3]["embeds"][0]["title"]
            for call in morning.request.call_args_list
            if call.args[1] == "POST"
        ]
        self.assertTrue(any("已跳过" in title for title in titles))
        # 不变量 #66：计划里跳过的一场也写一行索引。
        (_dir, row), _ = morning.index.call_args
        self.assertEqual((row["status"], row["skip_reason"], row["failure"]), ("skipped", "plan", None))
        morning.index.assert_called_once()
        for phase in ("pm", "now"):
            with self.subTest(phase=phase):
                other = self._execute(phase)
                other.opened.assert_called_once()
                # 开游戏那一步炸了：启动失败也写一行。
                (_dir, row), _ = other.index.call_args
                self.assertEqual((row["status"], row["failure"]), ("failed", "startup"))

    def test_a_skipped_row_points_at_who_set_the_skip(self) -> None:
        """「跳过本场」留了操作记录：被跳过那场的索引行写明何时、从哪个入口设的（11-21～23 晚场查不到）。"""
        unknown = self._execute("am")
        (_dir, row), _ = unknown.index.call_args
        self.assertIn("skip_log.jsonl 里没有这一场设跳过的记录", row["detail"])
        self.assertIsNone(row["skip_change"])
        set_at = datetime(2026, 8, 7, 23, 59, 30, tzinfo=BEIJING)
        maa_common.record_skip_change("am", True, at=set_at.replace(day=8, hour=7, minute=41), entry="gui")
        maa_common.record_skip_change("pm", True, at=set_at.replace(day=8, hour=7, minute=42), entry="ios")
        maa_common.record_skip_change("am", True, at=set_at, entry="ios")  # 前一天的不算
        skipped = self._execute("am")
        (_dir, row), _ = skipped.index.call_args
        self.assertEqual(row["detail"], "08-08 07:41:30 设为跳过本场，入口：Mac App")
        self.assertEqual(row["skip_change"], {"at": "2026-08-08T07:41:30+08:00", "entry": "gui"})
        self.assertIsNone(row["log"])  # 没开游戏就没有日志

    def test_each_phase_snapshots_its_own_stage(self) -> None:
        morning = self._execute("am")
        evening = self._execute("pm")
        # 早场被跳过前也会先落一份快照，晚场则走默认关。
        # 第一笔是快照；之后还会写战报文件（不变量 #63），不能看最后一笔。
        self.assertEqual(morning.snapshot.call_args_list[0].args[1]["plan"]["stage"], "CE-6")
        self.assertEqual(evening.snapshot.call_args_list[0].args[1]["plan"]["stage"], "1-7")

    def test_should_skip_never_silences_a_manual_run(self) -> None:
        skipped = maa_common.normalize_plan({"skip": True})
        self.assertTrue(maa_daily.should_skip(skipped, "am"))
        self.assertTrue(maa_daily.should_skip(skipped, "pm"))
        self.assertFalse(maa_daily.should_skip(skipped, "now"))


class EmulatorProbeSharedTests(unittest.TestCase):
    """四期 1d：一份探测实现，四条自动链路共用（D18 / 不变量 #24）。"""

    def test_there_is_exactly_one_probe_implementation(self) -> None:
        import maa_copilot_worker

        for module in (
            maa_daily,
            maa_depot,
            maa_action,
            maa_copilot_worker,
        ):
            with self.subTest(module=module.__name__):
                # 调用方只经 `maa_playcover.game_is_online()` 走，不留自己的同名引用。
                self.assertIs(module.maa_playcover, maa_playcover)
                self.assertFalse(hasattr(module, "game_is_online"))
        for name in ("maa_daily.py", "maa_common.py"):
            source = (ROOT / "scripts" / name).read_text(encoding="utf-8")
            self.assertNotIn("def game_is_online", source)

    def test_scripts_never_from_import_the_device_layer(self) -> None:
        # 设备函数只在 `maa_playcover` 一处打桩；`from maa_playcover import x`
        # 会在调用方留一份独立引用，桩打在 maa_playcover 上就漏过去了。
        offenders = []
        for path in sorted((ROOT / "scripts").glob("*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for node in ast.walk(tree):
                if isinstance(node, ast.ImportFrom) and node.module == "maa_playcover":
                    offenders.append(f"{path.name}:{node.lineno}")
        self.assertEqual(offenders, [])

    def test_a_busy_emulator_stops_the_copilot_round_before_it_opens_anything(self) -> None:
        import maa_copilot_worker as worker

        token = "a" * 12
        queued = {
            "token": token,
            "status": "queued",
            "activity_key": "SideStory「月行水上」|SR",
            "entries": [
                {"stage": "SR-5", "stage_id": "act54side_05", "mode": "normal",
                 "candidate": {"id": 7}, "sanity_cost": 12}
            ],
        }
        with tempfile.TemporaryDirectory() as raw:
            searches = Path(raw) / "searches"
            searches.mkdir()
            (searches / f"{token}.json").write_text(
                json.dumps(queued), encoding="utf-8"
            )
            notices: list[tuple[str, str]] = []
            with patch.object(maa_copilot, "SEARCHES_DIR", searches), patch.object(
                worker, "state_lock", return_value=contextlib.nullcontext()
            ), patch.object(
                worker, "load_config", return_value={"channel_id": "1"}
            ), patch.object(
                maa_playcover, "game_is_online", return_value=(True, "游戏进程在跑")
            ), patch.object(
                worker, "_notice",
                side_effect=lambda c, t, b, col: notices.append((t, b)),
            ), patch.object(worker, "merge_last_run") as merge, patch.object(
                worker, "RUNS_DIR", Path(raw)
            ), patch.object(
                worker, "_fight_one"
            ) as fight, patch.object(maa_playcover, "launch_game") as launch_game:
                code = worker._batch_run_locked(queued)
            restored = json.loads((searches / f"{token}.json").read_text("utf-8"))
        self.assertEqual(code, 0)
        launch_game.assert_not_called()
        fight.assert_not_called()
        # 这一轮放回排程，watcher 下一 tick 再试；跳过必须可见（护栏 4）。
        self.assertEqual(restored["status"], "scheduled")
        self.assertIn("明日方舟正在运行", notices[0][1])
        self.assertIn("游戏进程在跑", notices[0][1])
        self.assertEqual(merge.call_args.args[0]["skip_reason"], "game_busy")


    def test_a_busy_emulator_leaves_the_depot_snapshot_untouched(self) -> None:
        at = datetime(2026, 9, 9, 4, 30, tzinfo=BEIJING)
        previous = "2026-09-02T04:30:00+08:00"
        context = unittest.mock.MagicMock()
        context.__enter__.return_value = True
        context.__exit__.return_value = False
        with tempfile.TemporaryDirectory() as raw:
            depot_path = Path(raw) / "depot.json"
            maa_common.atomic_write_json(
                depot_path, {"snapshot_at": previous, "snapshot_items": {}}
            )
            with patch.object(
                maa_depot,
                "_state",
                side_effect=lambda path=depot_path: maa_common.load_json(path, {}),
            ), patch.object(maa_depot, "run_lock", return_value=context), patch.object(
                maa_playcover, "game_is_online", return_value=(True, "游戏进程在跑")
            ), patch.object(
                maa_depot, "report_game_busy"
            ) as report, patch.object(
                maa_depot, "reconcile"
            ) as writer, patch.object(maa_playcover, "launch_game") as launch_game:
                # Depot 调的是 `maa_playcover.launch_game`；桩在 `maa_daily` 上
                # 下面的 assert_not_called() 就永远成立，什么也证明不了。
                result = maa_depot.run_if_due({"channel_id": "1"}, at=at)
            after = json.loads(depot_path.read_text(encoding="utf-8"))
        self.assertEqual(result["status"], "skipped_busy")
        # `snapshot_at` 不能动：动了这次「没跑」就会被记成一次成功对表，
        # 7 天间隔白白往后推一周。
        self.assertEqual(result["snapshot_at"], previous)
        self.assertEqual(after["snapshot_at"], previous)
        writer.assert_not_called()
        launch_game.assert_not_called()
        self.assertEqual(
            report.call_args.kwargs["state_update"]["depot_status"], "skipped_busy"
        )

    def test_the_shared_busy_report_writes_state_and_posts_a_grey_card(self) -> None:
        at = datetime(2026, 9, 9, 8, 0, tzinfo=BEIJING)
        with patch.object(maa_common, "merge_last_run") as merge, patch.object(
            maa_common, "discord_request"
        ) as request:
            maa_common.report_game_busy(
                {"channel_id": "123"},
                title="⏭️ 测试已跳过",
                reason="模拟器在用",
                detail="进程在跑",
                at=at,
                state_update={"status": "skipped"},
                token="token",
            )
        self.assertEqual(merge.call_args.args[0], {"status": "skipped"})
        embed = request.call_args.args[3]["embeds"][0]
        self.assertEqual(embed["color"], 0x99AAB5)
        self.assertIn("进程在跑", embed["description"])

    def test_a_failing_report_is_never_swallowed(self) -> None:
        with patch.object(
            maa_common, "merge_last_run", side_effect=OSError("boom")
        ), patch.object(
            maa_common, "discord_request", side_effect=OSError("net")
        ):
            with self.assertRaises(RuntimeError) as caught:
                maa_common.report_game_busy(
                    {"channel_id": "1"},
                    title="t",
                    reason="r",
                    detail="d",
                    at=maa_common.now_beijing(),
                    state_update={},
                    token="token",
                )
        self.assertIn("状态写入失败", str(caught.exception))
        self.assertIn("告警发送失败", str(caught.exception))


class SanityYieldTests(unittest.TestCase):
    """D11：理智不够刷默认关时让路，估不出一律照常刷。"""

    def setUp(self) -> None:
        self.plan = maa_common.normalize_plan(
            {"stage": "CE-6", "medicine": "expiring", "tasks": {}}
        )
        self.plan["annihilation"] = True
        self.config: maa_common.Config = {
            "medicine_expire_days": 2,
            "fight_times": 2147483647,
            "recruit_times": 4,
        }
        self.at = datetime(2026, 9, 9, 22, 0, tzinfo=BEIJING)

    def _yield(self, *, sanity, cost: int | None = 18):
        roster = None if sanity is None else {"sanity": {
            "current": sanity, "max": 135,
            "server_current_at": int(self.at.timestamp()),
            "last_ap_add_at": int(self.at.timestamp()),
        }}
        with patch.object(
            maa_copilot, "load_stage_index",
            return_value={"codes": {"CE-6": "wk_melee_6"},
                          "stages": {"wk_melee_6": "CE-6"}},
        ), patch.object(maa_copilot, "stage_sanity_cost", return_value=cost), \
             patch.object(maa_copilot, "load_roster", return_value=roster):
            return maa_daily.attach_sanity_yield(self.plan, self.config, self.at)

    def test_not_enough_sanity_drops_farming_and_keeps_annihilation(self) -> None:
        plan = self._yield(sanity=7)
        self.assertFalse(plan["farming"])
        self.assertIn("理智 7 不足以刷 CE-6", plan["farming_skip_reason"])
        rendered = maa_daily.render_daily_toml(plan, self.config)
        self.assertNotIn('name = "刷理智"', rendered)
        self.assertIn('name = "每日剿灭"', rendered)
        for name in ('name = "基建换班"', 'name = "公开招募"', 'name = "信用商店"',
                     'name = "领取奖励"', 'name = "返回主界面"'):
            self.assertIn(name, rendered)

    def test_enough_sanity_farms_as_usual(self) -> None:
        plan = self._yield(sanity=60)
        self.assertTrue(plan["farming"])
        self.assertIn('name = "刷理智"', maa_daily.render_daily_toml(plan, self.config))

    def test_an_unreadable_estimate_farms_as_usual(self) -> None:
        # 森空岛不可用 / 关卡理智未知 → 宁可多刷一场（不变量 #26 的精神）。
        self.assertTrue(self._yield(sanity=None)["farming"])
        self.assertTrue(self._yield(sanity=7, cost=None)["farming"])

    def test_a_throwing_probe_never_takes_the_farming_block_away(self) -> None:
        with patch.object(maa_copilot, "load_stage_index", side_effect=OSError("boom")):
            with contextlib.redirect_stdout(io.StringIO()):
                plan = maa_daily.attach_sanity_yield(self.plan, self.config, self.at)
        self.assertTrue(plan["farming"])

    def test_two_independent_switches_cover_all_four_combinations(self) -> None:
        for annihilation, farming in ((True, True), (True, False),
                                      (False, True), (False, False)):
            with self.subTest(annihilation=annihilation, farming=farming):
                rendered = maa_daily.render_daily_toml(
                    {**self.plan, "annihilation": annihilation, "farming": farming},
                    self.config,
                )
                self.assertEqual('name = "每日剿灭"' in rendered, annihilation)
                self.assertEqual('name = "刷理智"' in rendered, farming)

    def test_the_daily_no_longer_dispatches_a_clearing_round(self) -> None:
        self.assertFalse(hasattr(maa_daily, "dispatch_clearing_round"))
        self.assertFalse(hasattr(maa_daily, "report_clearing_dispatch_failure"))
        self.assertFalse(hasattr(maa_daily, "attach_clearing_yield"))


class DropReportTests(unittest.TestCase):
    """步骤 5：日常掉落匿名上报一图流 / 企鹅物流（回馈步骤 3 的数据源）。"""

    def setUp(self) -> None:
        self.plan = maa_common.normalize_plan({"stage": "1-7", "tasks": {}})
        self.plan["farming_drops"] = {"30013": 40}
        self.plan["farming_fallback_stage"] = "CE-6"
        self.config: maa_common.Config = {
            "medicine_expire_days": 2,
            "fight_times": 2147483647,
            "recruit_times": 4,
        }

    def _fight_blocks(self, rendered: str) -> list[str]:
        return [block for block in rendered.split("[[tasks]]") if 'type = "Fight"' in block]

    def test_every_fight_block_reports_anonymously_by_default(self) -> None:
        rendered = maa_daily.render_daily_toml(self.plan, self.config)
        blocks = self._fight_blocks(rendered)
        # 每日剿灭 + 刷理智 + 刷理智·续。
        self.assertEqual(len(blocks), 3)
        for block in blocks:
            self.assertIn("report_to_yituliu = true", block)
            self.assertIn("report_to_penguin = true", block)
            # ID 一律空串 = 匿名，任何情况下都不带账号标识。
            self.assertIn('yituliu_id = ""', block)
            self.assertIn('penguin_id = ""', block)

    def test_the_switch_removes_every_report_line_and_nothing_else(self) -> None:
        on = maa_daily.render_daily_toml(self.plan, self.config)
        off = maa_daily.render_daily_toml(
            self.plan, {**self.config, "report_drops": False}
        )
        for marker in ("report_to_yituliu", "report_to_penguin", "yituliu_id", "penguin_id"):
            self.assertNotIn(marker, off)
        # 差别**只有**上报那四行：把它们删掉两份必须一模一样。
        stripped = "\n".join(
            line
            for line in on.splitlines()
            if not line.startswith(("report_to_", "yituliu_id", "penguin_id"))
        )
        self.assertEqual(stripped, off.rstrip("\n") if off.endswith("\n") else off)

    def test_the_safety_literals_are_untouched_by_reporting(self) -> None:
        for report in (True, False):
            rendered = maa_daily.render_daily_toml(
                self.plan, {**self.config, "report_drops": report}
            )
            with self.subTest(report=report):
                for block in self._fight_blocks(rendered):
                    self.assertIn("medicine = 0", block)
                    self.assertIn("stone = 0", block)
                    self.assertIn("series = 0", block)
                self.assertNotIn("stone = 1", rendered)


class AwardAndMallOptionTests(unittest.TestCase):
    """步骤 5：Award 三个开关 + Mall 细化，全部从 `config.json` 读。"""

    def setUp(self) -> None:
        self.plan = maa_common.normalize_plan({"stage": "1-7", "tasks": {}})
        self.config: maa_common.Config = {
            "medicine_expire_days": 2,
            "fight_times": 2147483647,
            "recruit_times": 4,
        }

    def _award(self, config: maa_common.Config) -> str:
        rendered = maa_daily.render_daily_toml(self.plan, config)
        return next(b for b in rendered.split("[[tasks]]") if 'type = "Award"' in b)

    def _mall(self, config: maa_common.Config) -> str:
        rendered = maa_daily.render_daily_toml(self.plan, config)
        return next(b for b in rendered.split("[[tasks]]") if 'type = "Mall"' in b)

    def test_award_defaults_match_the_behaviour_before_the_switches(self) -> None:
        block = self._award(self.config)
        for line in ("orundum = false", "mining = false", "specialaccess = false"):
            self.assertIn(line, block)
        # 领日常 / 周常 / 邮件这三条不受开关影响。
        self.assertIn("award = true", block)
        self.assertIn("mail = true", block)

    def test_award_switches_come_from_config(self) -> None:
        block = self._award(
            {
                **self.config,
                "award_orundum": True,
                "award_mining": True,
                "award_specialaccess": True,
            }
        )
        for line in ("orundum = true", "mining = true", "specialaccess = true"):
            self.assertIn(line, block)

    def test_a_non_boolean_switch_is_read_as_off(self) -> None:
        block = self._award({**self.config, "award_orundum": "yes"})  # pyright: ignore[reportArgumentType]  # 故意传坏值
        self.assertIn("orundum = false", block)

    def test_mall_defaults_stay_empty_and_off(self) -> None:
        block = self._mall(self.config)
        self.assertIn("buy_first = []", block)
        self.assertIn("blacklist = []", block)
        self.assertIn("reserve_max_credit = false", block)
        self.assertIn("only_buy_discount = false", block)
        # 信用作战仍然固定关（借助战，不变量 #15 的精神）。
        self.assertIn("credit_fight = false", block)

    def test_mall_lists_come_from_config_and_go_through_the_whitelist(self) -> None:
        block = self._mall(
            {
                **self.config,
                "mall_buy_first": [
                    "招聘许可",
                    "技能概要·卷3",
                    '坏"名字',          # 引号会撬开 TOML 字符串
                    "x" * 40,           # 超长
                    "赤金\n注入",        # 换行
                    42,                  # 根本不是字符串  # pyright: ignore[reportArgumentType]  # 故意传坏值
                ],
                "mall_blacklist": ["碳"],
                "mall_reserve_max_credit": True,
                "mall_only_buy_discount": True,
            }
        )
        self.assertIn('buy_first = ["招聘许可", "技能概要·卷3"]', block)
        self.assertIn('blacklist = ["碳"]', block)
        self.assertIn("reserve_max_credit = true", block)
        self.assertIn("only_buy_discount = true", block)
        for rejected in ('坏"名字', "x" * 40, "注入"):
            self.assertNotIn(rejected, block)

    def test_a_broken_list_never_takes_the_whole_render_down(self) -> None:
        block = self._mall({**self.config, "mall_buy_first": "招聘许可"})  # pyright: ignore[reportArgumentType]  # 故意传坏值
        self.assertIn("buy_first = []", block)





class ProgressFileTests(unittest.TestCase):
    """不变量 #65：`runs/<场>.progress.json` 跟着同一个 5 秒循环写，写失败不影响跑场。"""

    PLAN = cast(maa_common.Plan, {**maa_common.normalize_plan({"stage": "1-7"}), "annihilation": True})
    STREAM = [
        "StartUp Start", "StartUp Completed",
        "Fight Start", "Fight Completed",          # 剿灭
        "Fight Start", "Current sanity: 120/207",  # 刷理智
        "Mission started (6 times, use 36 sanity)",
        "Drops: 固源岩: 8, 龙门币: 432",
    ]

    def setUp(self) -> None:
        isolate_stage_index(self)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)

    def _tracker(self, plan: maa_common.Plan | None = None) -> maa_daily.RunProgressFile:
        return maa_daily.RunProgressFile(
            self.dir / "2026-11-09-am.progress.json", phase="am", plan=plan or self.PLAN,
            config=cast(maa_common.Config, {}), started=datetime(2026, 11, 9, 8, 0, tzinfo=BEIJING),
        )

    def _read(self) -> dict[str, Any]:
        return json.loads((self.dir / "2026-11-09-am.progress.json").read_text("utf-8"))

    def test_a_normal_run_tracks_steps_fight_and_final_state(self) -> None:
        tracker = self._tracker()
        self.assertEqual(self._read()["status"], "running")
        tracker.boot()
        self.assertEqual(self._read()["current"], "startup")
        with patch.object(maa_daily, "_stage_ap_cost", return_value=6):
            tracker.update(self.STREAM, live=self.STREAM)
        data = self._read()
        states = {step["key"]: step["state"] for step in data["steps"]}
        self.assertEqual(states["startup"], "done")
        self.assertEqual(states["annihilation"], "done")
        self.assertEqual(states["fight"], "running")
        self.assertEqual(data["current"], "fight")
        self.assertEqual(data["fight"]["done"], 6)
        self.assertEqual(data["fight"]["estimate"], 6 + 120 // 6)
        self.assertEqual(data["fight"]["sanity"], {"current": 120, "max": 207})
        self.assertIn({"name": "固源岩", "count": 8}, data["fight"]["drops"])
        self.assertIsNone(data["eta"])  # 没有历史
        rest = ["Fight Completed", "Infrast Start", "Infrast Completed", "Recruit Start",
                "Recruit Completed", "Mall Start", "Mall Completed", "Award Start", "Award Completed"]
        tracker.finish("success", self.STREAM + rest)
        data = self._read()
        self.assertEqual(data["status"], "success")
        self.assertIsNone(data["current"])
        self.assertTrue(all(step["state"] == "done" for step in data["steps"]), data["steps"])
        self.assertTrue(all(step["finished_at"] for step in data["steps"]))
        # 下一场就有历史可算 ETA。
        nxt = maa_daily.RunProgressFile(
            self.dir / "2026-11-09-pm.progress.json", phase="pm", plan=self.PLAN,
            config=cast(maa_common.Config, {}), started=datetime(2026, 11, 9, 22, 0, tzinfo=BEIJING),
        )
        self.assertEqual(set(nxt.history), {key for key, *_ in maa_daily.PROGRESS_STEPS})
        self.assertIsNotNone(nxt.payload()["eta"])

    def test_skipped_steps_and_unfinished_steps_on_failure(self) -> None:
        plan = cast(maa_common.Plan, {**self.PLAN, "annihilation": False,
                                      "tasks": {**self.PLAN["tasks"], "mall": False}})
        tracker = self._tracker(plan)
        tracker.update(["StartUp Start", "StartUp Completed", "Fight Start"], live=None)
        tracker.finish("failed")
        states = {step["key"]: step["state"] for step in self._read()["steps"]}
        self.assertEqual(states["annihilation"], "skipped")
        self.assertEqual(states["mall"], "skipped")
        self.assertEqual(states["fight"], "failed")
        self.assertEqual(states["award"], "skipped")

    def test_offline_restart_writes_a_note_in_plain_words(self) -> None:
        tracker = self._tracker()
        with patch.object(
            maa_daily, "run_maa", side_effect=[(1, OFFLINE_LOG, []), (0, HEALTHY_LOG, [])]
        ), patch.object(maa_daily.time, "sleep"), patch.object(
            maa_daily, "conf_probe", return_value=""
        ), patch.object(maa_playcover, "restart_game", return_value=[]), patch.object(
            maa_playcover, "settle_game_window", return_value=""
        ):
            code, *_rest = maa_daily.run_maa_resilient(
                cast(maa_common.Config, {"maa_run_timeout": 3000}), self.dir / "run.log",
                "token", "1", "2", progress=tracker,
            )
        self.assertEqual(code, 0)
        notes = [note["text"] for note in self._read()["notes"]]
        self.assertEqual(notes, ["游戏没登录上，2 分钟后重启（1/2）"])

    def test_cancelled_run_writes_the_final_state(self) -> None:
        result = CancelledRunTests._execute(cast(Any, self))
        self.assertEqual(result.progress["status"], "cancelled")
        self.assertIsNone(result.progress["current"])
        self.assertIn("已按你的要求停下", [note["text"] for note in result.progress["notes"]])
        self.assertTrue(str(result.merge.call_args_list[0].args[0]["progress"]).endswith(
            "2026-11-09-am-080000.progress.json"))

    def test_two_manual_runs_on_same_day_never_overwrite_each_other(self) -> None:
        """S1-1：同日连跑两场手动场，五类文件均以 run_id 唯一命名、互不覆盖。"""
        with tempfile.TemporaryDirectory() as raw:
            runs_dir = Path(raw)
            first_at = datetime(2026, 11, 21, 14, 32, 5, tzinfo=BEIJING)
            second_at = datetime(2026, 11, 21, 15, 10, 22, tzinfo=BEIJING)
            for moment in (first_at, second_at):
                lock = unittest.mock.MagicMock()
                lock.__enter__.return_value = True
                lock.__exit__.return_value = False
                with contextlib.ExitStack() as stack:
                    stack.enter_context(patch.object(maa_daily, "RUNS_DIR", runs_dir))
                    stack.enter_context(patch.object(maa_daily, "now_beijing", return_value=moment))
                    stack.enter_context(patch.object(maa_daily, "load_config", return_value={"maa_config_dir": raw}))
                    stack.enter_context(patch.object(maa_daily, "load_json", return_value={}))
                    stack.enter_context(patch.object(maa_daily, "effective_plan", return_value=maa_common.normalize_plan({"stage": "1-7"})))
                    stack.enter_context(patch.object(maa_daily, "run_lock", return_value=lock))
                    stack.enter_context(patch.object(maa_daily, "cleanup_run_files"))
                    stack.enter_context(patch.object(maa_daily, "atomic_write_text"))
                    stack.enter_context(patch.object(maa_daily, "should_skip", return_value=False))
                    stack.enter_context(patch.object(maa_daily, "upstream_hard_block", return_value=""))
                    stack.enter_context(patch.object(maa_daily, "merge_last_run"))
                    stack.enter_context(patch.object(maa_daily, "require_executable"))
                    stack.enter_context(patch.object(maa_playcover, "verify_game_installed"))
                    stack.enter_context(patch.object(maa_playcover, "launch_game"))
                    stack.enter_context(patch.object(maa_playcover, "wait_for_game"))
                    stack.enter_context(patch.object(maa_playcover, "settle_game_window", return_value=""))
                    stack.enter_context(patch.object(maa_daily, "run_maa_resilient", return_value=(0, [], [], 0, 0)))
                    stack.enter_context(patch.object(maa_daily, "capture_home_screenshot", side_effect=lambda _c, p: (p.write_bytes(b"PNG"), (True, "", True, ""))[1]))
                    stack.enter_context(patch.object(maa_playcover, "close_game", return_value=[]))
                    code = maa_daily.execute("now")
                self.assertEqual(code, 0)
            for run_id in ("2026-11-21-now-143205", "2026-11-21-now-151022"):
                self.assertTrue((runs_dir / f"{run_id}.json").is_file())
                self.assertTrue((runs_dir / f"{run_id}.png").is_file())
                self.assertTrue((runs_dir / f"{run_id}-report.json").is_file())
                self.assertTrue((runs_dir / f"{run_id}.progress.json").is_file())
            # 历史读取兼容旧 <日期>-<场次> 命名
            legacy = runs_dir / "2026-11-20-pm-report.json"
            legacy.write_text("{}", encoding="utf-8")
            self.assertEqual(
                maa_common.resolve_run_artifact(runs_dir, "2026-11-20-pm-220000", "-report.json"),
                legacy,
            )

    def test_a_failing_write_never_touches_the_run(self) -> None:
        blocker = self.dir / "not-a-dir"
        blocker.write_text("x", encoding="utf-8")
        with contextlib.redirect_stderr(io.StringIO()):
            tracker = maa_daily.RunProgressFile(
                blocker / "x.progress.json", phase="am", plan=self.PLAN,
                config=cast(maa_common.Config, {}), started=datetime(2026, 11, 9, 8, 0, tzinfo=BEIJING),
            )
            tracker.boot()
            tracker.update(["garbage"])
            tracker.note("no_such_kind")
            tracker.finish("success", [])
        with contextlib.redirect_stderr(io.StringIO()):
            result = DiscordOptionalTests._execute(
                cast(Any, self), {}, progress_path=blocker / "pm.progress.json"
            )
        self.assertEqual(result.code, 0)
        self.assertEqual(result.finished["status"], "success")

    def test_sample_fixture_matches_what_we_write(self) -> None:
        sample = json.loads((Path(__file__).parent / "fixtures" / "progress_sample.json").read_text("utf-8"))
        written = self._tracker().payload()
        self.assertEqual(set(sample), set(written))
        self.assertEqual(set(sample["fight"]), set(written["fight"]))
        self.assertEqual(set(sample["steps"][0]), set(written["steps"][0]))
        self.assertEqual(set(sample["notes"][0]), {"at", "text"})
        self.assertEqual([s["key"] for s in sample["steps"]], [s["key"] for s in written["steps"]])
        self.assertEqual(sample["schema_version"], maa_daily.PROGRESS_SCHEMA_VERSION)


if __name__ == "__main__":
    unittest.main()
