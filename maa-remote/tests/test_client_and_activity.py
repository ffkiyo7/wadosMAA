"""2026-12-02 一批：客户端过时、活动按游戏数据认、截止提醒、上游适配推送、每小时资源检查、开跑前自愈。

来由：12-02 早场游戏要整包更新，MAA 把「客户端版本已过时」当成没登录上重启了三趟；同一天
新活动「星星不愿入睡」07:00 开了，MAA 上游的活动列表半天没收录，抄作业页一直「没有活动」。
"""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "tests"))

import _isolation  # noqa: E402
import _helpers  # noqa: E402
import maa_action  # noqa: E402
import maa_common  # noqa: E402
import maa_activity_watch  # noqa: E402
import maa_copilot  # noqa: E402
import maa_daily  # noqa: E402
import maa_gamedata  # noqa: E402
import maa_plan_card  # noqa: E402
import maa_upstream  # noqa: E402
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


def _ts(*args: int) -> int:
    return int(datetime(*args, tzinfo=BEIJING).timestamp())  # type: ignore[misc]


def _stage(code: str, zone: str, *, story: bool = False) -> dict:
    return {"code": code, "zone_id": zone, "story": story, "ap_cost": 0 if story else 12, "unlock": []}


# 和真实游戏数据同形：星星不愿入睡（DS，新活动）+ 雪山降临1101 复刻（OS，关卡挂在复刻区域下）。
LAYOUT = {
    "stages": {
        "act56side_st01": _stage("DS-ST-1", "act56side_zone1", story=True),
        "act56side_tr01": _stage("DS-TR-1", "act56side_zone1"),
        "act56side_01": _stage("DS-1", "act56side_zone1"),
        "act56side_02": _stage("DS-2", "act56side_zone1"),
        "act56side_03": _stage("DS-3", "act56side_zone1"),
        "act56side_ex01": _stage("DS-EX-1", "act56side_zone2"),
        "act46side_01": _stage("OS-1", "act46sre_zone1"),
        "act46side_02": _stage("OS-2", "act46sre_zone1"),
    },
    "zones": {},
    "activities": {
        "act56side": {"name": "星星不愿入睡", "replicate": False,
                      "start": _ts(2026, 12, 2, 7), "end": _ts(2026, 12, 16, 3, 59, 59),
                      "reward_end": _ts(2026, 12, 23, 3, 59, 59)},
        "act46sre": {"name": "雪山降临1101", "replicate": True,
                     "start": _ts(2026, 11, 22, 4), "end": _ts(2026, 12, 2, 3, 59, 59),
                     "reward_end": _ts(2026, 12, 6, 3, 59, 59)},
    },
    "zone_activity": {
        "act56side_zone1": "act56side", "act56side_zone2": "act56side",
        "act46sre_zone1": "act46sre",
    },
}
DS_KEY = "SideStory「星星不愿入睡」|DS"
OS_KEY = "SideStory「雪山降临1101」复刻|OS"


def _layout():
    return json.loads(json.dumps(LAYOUT))


class GamedataActivityTests(unittest.TestCase):
    def test_extract_keeps_only_activities_with_stages_and_their_zones(self) -> None:
        table = {
            "basicInfo": {
                "act56side": {"name": "星星不愿入睡", "hasStage": True, "isReplicate": False,
                              "startTime": 1, "endTime": 2, "rewardEndTime": 3},
                "act29login": {"name": "登录", "hasStage": False,
                               "startTime": 1, "endTime": 2, "rewardEndTime": 3},
            },
            "zoneToActivity": {"act56side_zone1": "act56side", "act29login_zone": "act29login"},
        }
        data = maa_gamedata.extract_activities(table)
        self.assertEqual(list(data["activities"]), ["act56side"])
        self.assertEqual(data["zone_activity"], {"act56side_zone1": "act56side"})
        self.assertEqual(data["activities"]["act56side"]["reward_end"], 3)

    def test_keys_match_the_maa_activity_list_for_originals_and_reruns(self) -> None:
        """key 和线上账本里的写法一字不差，换来源不会把账本归档。"""
        layout = _layout()
        new = maa_gamedata.open_activities(layout, datetime(2026, 12, 2, 14, tzinfo=BEIJING))
        self.assertEqual([entry["key"] for entry in new], [DS_KEY])
        self.assertEqual(new[0]["end"], datetime(2026, 12, 16, 3, 59, 59, tzinfo=BEIJING))
        self.assertEqual(new[0]["reward_end"], datetime(2026, 12, 23, 3, 59, 59, tzinfo=BEIJING))
        rerun = maa_gamedata.open_activities(layout, datetime(2026, 11, 25, tzinfo=BEIJING))
        self.assertEqual([entry["key"] for entry in rerun], [OS_KEY])

    def test_story_and_tutorial_stages_are_not_activity_stages(self) -> None:
        codes = maa_gamedata.activity_stage_map(_layout(), "act56side")
        self.assertEqual(sorted(codes), ["DS-1", "DS-2", "DS-3", "DS-EX-1"])

    def test_the_shop_window_counts_only_when_asked(self) -> None:
        at = datetime(2026, 12, 4, 12, tzinfo=BEIJING)  # 复刻关卡已关、商店还开着
        self.assertEqual(
            [e["key"] for e in maa_gamedata.open_activities(_layout(), at)], [DS_KEY])
        self.assertEqual(
            sorted(e["key"] for e in maa_gamedata.open_activities(_layout(), at, until="reward_end")),
            sorted([DS_KEY, OS_KEY]))

    def _fetch_base(
        self, layout: dict, *, sha: str, config: maa_common.Config | None = None, force: bool = False
    ):
        with tempfile.TemporaryDirectory() as raw, \
                patch.object(maa_gamedata, "GAMEDATA_PATH", Path(raw) / "gamedata.json"), \
                patch.object(maa_gamedata, "_remote_head", return_value=sha) as head:
            at = datetime(2026, 12, 2, 12, tzinfo=BEIJING)
            base = maa_gamedata._fetch_base(config or {}, layout, force, at)
            written = (Path(raw) / "gamedata.json").exists()
        return base, head.call_count, written

    def _cached(self, **overrides) -> dict:
        at = datetime(2026, 12, 2, 12, tzinfo=BEIJING)
        return {**_layout(), "fetched_at": (at - timedelta(hours=3)).isoformat(),
                "checked_at": (at - timedelta(hours=2)).isoformat(), "sha": "a" * 40, **overrides}

    def test_the_commit_is_asked_hourly_and_only_a_new_commit_is_fetched(self) -> None:
        base, asked, written = self._fetch_base(self._cached(), sha="a" * 40)
        self.assertIsNone(base)
        self.assertEqual(asked, 1)
        self.assertTrue(written)  # 记下这次问过了
        base, _asked, _written = self._fetch_base(self._cached(), sha="b" * 40)
        self.assertEqual(base, maa_gamedata.GAMEDATA_COMMIT_BASE.format(sha="b" * 40))
        recent = self._cached(checked_at=datetime(2026, 12, 2, 11, 30, tzinfo=BEIJING).isoformat())
        base, asked, _written = self._fetch_base(recent, sha="b" * 40)
        self.assertIsNone(base)
        self.assertEqual(asked, 0)

    def test_a_cache_without_activities_is_fetched_again(self) -> None:
        base, _asked, _written = self._fetch_base(self._cached(activities={}), sha="a" * 40)
        self.assertIsNotNone(base)

    def test_a_custom_source_keeps_the_daily_refresh_and_never_asks_github(self) -> None:
        config: maa_common.Config = {"gamedata_base_url": "https://mirror.example/excel"}
        base, asked, _written = self._fetch_base(self._cached(), sha="b" * 40, config=config)
        self.assertIsNone(base)
        self.assertEqual(asked, 0)
        stale = self._cached(fetched_at=datetime(2026, 11, 30, tzinfo=BEIJING).isoformat())
        base, _asked, _written = self._fetch_base(stale, sha="b" * 40, config=config)
        self.assertEqual(base, "https://mirror.example/excel")


class CurrentActivityTests(unittest.TestCase):
    """游戏数据优先认当期活动：MAA 上游还没收录时，抄作业页也知道活动开了。"""

    at = datetime(2026, 12, 2, 14, tzinfo=BEIJING)

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cache = Path(self.tmp.name) / "StageActivityV2.json"  # 不存在：MAA 列表读不到
        patcher = patch.object(maa_gamedata, "load_layout", side_effect=_layout)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_the_key_comes_from_game_data_while_maa_has_not_listed_it(self) -> None:
        config: maa_common.Config = {"maa_activity_cache": str(self.cache)}
        self.assertEqual(maa_plan_card.current_activity_key(config, self.at), DS_KEY)
        activity = maa_plan_card.current_activity(config, self.at)
        self.assertEqual(activity, {
            "name": "星星不愿入睡",
            "start_at": "2026-12-02T07:00:00+08:00",
            "end_at": "2026-12-16T03:59:59+08:00",
            "reward_end_at": "2026-12-23T03:59:59+08:00",
            "stages": [],
        })
        self.assertIn("截止 12-16 03:59", maa_plan_card.activity_deadline_text(config, self.at))

    def _list(self, codes: dict, supported: set):
        index = {"codes": codes, "stages": {v: k for k, v in codes.items()}}
        with patch.object(maa_copilot, "load_stage_index", return_value=index), \
                patch.object(maa_copilot, "copilot_nav_checker",
                             return_value=lambda code: (code in supported, "" if code in supported else "无导航")), \
                patch.object(maa_plan_card, "WATCH_PATH", Path(self.tmp.name) / "watch.json"), \
                patch.object(maa_plan_card, "stage_drops", return_value={}), \
                patch.object(maa_plan_card, "_scheduled_stages", return_value={}), \
                patch.object(maa_copilot, "load_ledger", return_value={}), \
                patch.object(maa_copilot, "load_roster", return_value=None):
            config: maa_common.Config = {"maa_activity_cache": str(self.cache)}
            rows, in_activity = maa_plan_card.copilot_card_stages(config, self.at)
            adaptation = maa_plan_card.activity_adaptation(config, self.at)
        return rows, in_activity, adaptation

    def test_nothing_adapted_yet_is_an_empty_activity_list_not_supply_stages(self) -> None:
        rows, in_activity, adaptation = self._list({}, set())
        self.assertEqual((rows, in_activity), ([], True))
        assert adaptation is not None
        self.assertEqual(adaptation["unadapted"], ["DS-1", "DS-2", "DS-3", "DS-EX-1"])

    def test_unadapted_stages_stay_out_of_the_list(self) -> None:
        codes = {"DS-1": "act56side_01", "DS-2": "act56side_02", "DS-3": "act56side_03"}
        rows, in_activity, adaptation = self._list(codes, {"DS-1", "DS-2"})
        self.assertTrue(in_activity)
        self.assertEqual([row["stage"] for row in rows], ["DS-1", "DS-2"])
        assert adaptation is not None
        self.assertEqual(adaptation["supported"], ["DS-1", "DS-2"])
        self.assertEqual(adaptation["unadapted"], ["DS-3", "DS-EX-1"])


class ClientVersionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.installed = "2.7.91"
        for patcher in (
            patch.object(maa_upstream, "CLIENT_PATH", Path(self.tmp.name) / "client.json"),
            patch.object(maa_upstream, "installed_client_version", side_effect=lambda _c: self.installed),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_versions_compare_by_number(self) -> None:
        self.assertGreater(maa_upstream.version_key("2.8.01"), maa_upstream.version_key("2.7.91"))
        self.assertEqual(maa_upstream.version_key("2.8.01"), maa_upstream.version_key("2.8.1"))

    def test_a_newer_store_version_only_reminds_and_never_blocks(self) -> None:
        with patch.object(maa_upstream, "appstore_client_version", return_value=("2.8.01", "")):
            result = maa_upstream.check_client_version({})
        self.assertEqual((result["behind"], result["store"]), (True, "2.8.01"))
        self.assertEqual(maa_upstream.client_outdated_reason({}), "")

    def test_a_failed_lookup_keeps_the_last_known_store_version(self) -> None:
        with patch.object(maa_upstream, "appstore_client_version", return_value=("2.8.01", "")):
            maa_upstream.check_client_version({})
        with patch.object(maa_upstream, "appstore_client_version", return_value=("", "断网")):
            result = maa_upstream.check_client_version({})
        self.assertTrue(result["behind"])
        self.assertEqual(result["error"], "断网")

    def test_a_confirmed_outdated_client_blocks_until_the_version_changes(self) -> None:
        with patch.object(maa_upstream, "appstore_client_version", return_value=("2.8.01", "")):
            maa_upstream.check_client_version({})
        self.assertEqual(maa_upstream.mark_client_outdated({}), "2.7.91")
        reason = maa_upstream.client_outdated_reason({})
        self.assertTrue(reason.startswith(maa_upstream.CLIENT_OUTDATED_PREFIX))
        self.assertIn("2.8.01", reason)
        self.assertEqual(maa_daily.prestart_kind(reason), "client_outdated")
        self.installed = "2.8.01"  # 在 PlayCover 装好新版本：不用清任何东西
        self.assertEqual(maa_upstream.client_outdated_reason({}), "")

    def test_copilot_dispatch_waits_for_the_client_update(self) -> None:
        maa_upstream.mark_client_outdated({})
        with patch.object(maa_action, "_copilot_blackout_reason", return_value=""), \
                patch.object(maa_action, "depot_window_reason", return_value=""), \
                patch.object(maa_action, "min_lead_reason", return_value=""):
            blocker = maa_action.dispatch_blocker({}, "")
        self.assertIn("已过时", blocker)


class DailyOutdatedClientTests(unittest.TestCase):
    def test_the_outdated_dialog_stops_the_run_instead_of_restarting(self) -> None:
        said: list[str] = []
        with tempfile.TemporaryDirectory() as raw, \
                patch.object(maa_daily, "client_outdated_on_screen", return_value=True), \
                patch.object(maa_upstream, "mark_client_outdated", return_value="2.7.91") as mark:
            stopped = maa_daily._stop_for_outdated_client({}, Path(raw) / "run.log", None, said.append)
        self.assertTrue(stopped)
        mark.assert_called_once()
        self.assertIn(maa_daily.CLIENT_OUTDATED_NOTE, said[0])
        # 补跑按「一直没登录上」跳过。
        self.assertIn(maa_daily.OFFLINE_GAVE_UP, said[0])

    def test_any_other_login_failure_still_restarts(self) -> None:
        with tempfile.TemporaryDirectory() as raw, \
                patch.object(maa_daily, "client_outdated_on_screen", return_value=False), \
                patch.object(maa_upstream, "mark_client_outdated") as mark:
            self.assertFalse(maa_daily._stop_for_outdated_client({}, Path(raw) / "run.log", None, print))
        mark.assert_not_called()

    def test_the_failure_is_classified_as_client_outdated_not_offline(self) -> None:
        line = f"{maa_daily.CLIENT_OUTDATED_NOTE}（本机 2.7.91）：……重启也{maa_daily.OFFLINE_GAVE_UP}，本场不再重启。"
        failure, evidence = maa_daily.daily_verdict(
            startup_error="", offline_gave_up=True, connect_gave_up=False, timed_out=False,
            proxy_batches=0, return_code=1, home_verified=False, cleanup_errors=[],
            inventory_error="", lines=["StartUp Start", "GameOffline", line],
        )
        self.assertEqual(failure, "client_outdated")
        self.assertIn("2.7.91", evidence["line"])
        self.assertIn("客户端", maa_daily.FAILURE_DETAIL["client_outdated"])
        self.assertIn("客户端", maa_daily.headline_note([], [], [line]))
        self.assertIn("客户端", maa_daily._offline_reason("StartUp", [line]))
        self.assertEqual(maa_daily._offline_reason("StartUp", []), "没登录上，获取网络配置失败")


class SelfHealTests(unittest.TestCase):
    def _git(self, repo: Path, *args: str) -> None:
        subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *args],
                       check=True, capture_output=True)

    def test_an_interrupted_git_is_rolled_back_to_the_last_commit(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            repo = Path(raw) / "MaaResource"
            repo.mkdir()
            self._git(repo, "init", "-q")
            (repo / "stages.json").write_text("[1]", encoding="utf-8")
            self._git(repo, "add", ".")
            self._git(repo, "commit", "-qm", "base")
            (repo / "stages.json").write_text("[1, 2", encoding="utf-8")  # 写到一半
            (repo / ".git" / "index.lock").write_text("", encoding="utf-8")
            note = maa_upstream.repair_resource_repo(repo)
            self.assertIn("index.lock", note)
            self.assertIn("恢复到本地最近的完整版本", note)
            self.assertEqual((repo / "stages.json").read_text(encoding="utf-8"), "[1]")
            self.assertFalse((repo / ".git" / "index.lock").exists())
            self.assertEqual(maa_upstream.repair_resource_repo(repo), "")

    def test_an_update_cut_off_halfway_is_rerun_inside_the_callers_lock(self) -> None:
        with patch.object(maa_upstream, "is_live_home", return_value=True), \
                patch.object(maa_upstream, "repair_resource_repo", return_value=""), \
                patch.object(maa_upstream, "load_upstream", return_value={"state": "running"}), \
                patch.object(maa_upstream, "run_lock_holder", return_value={"holder": "daily"}), \
                patch.object(maa_upstream, "_run_locked", return_value={"ok": True}) as rerun:
            note = maa_upstream.heal_interrupted_update({})
        self.assertIn("已重新更新", note)
        self.assertEqual(rerun.call_args.args[1], "self_heal")
        self.assertFalse(rerun.call_args.kwargs["include_cli"])

    def test_a_consistent_record_needs_no_rerun(self) -> None:
        with patch.object(maa_upstream, "is_live_home", return_value=True), \
                patch.object(maa_upstream, "repair_resource_repo", return_value=""), \
                patch.object(maa_upstream, "load_upstream", return_value={"state": "done", "hot_ok": True}), \
                patch.object(maa_upstream, "_run_locked") as rerun:
            self.assertEqual(maa_upstream.heal_interrupted_update({}), "")
        rerun.assert_not_called()


def _entry(at: datetime | None = None) -> dict:
    layout = _layout()
    entry = maa_gamedata.activity_entry(layout, "act56side")
    assert entry is not None
    return entry


class DeadlineReminderTests(unittest.TestCase):
    def test_reminder_times_follow_the_game_day(self) -> None:
        plan = {rid: send for rid, send, _deadline in maa_activity_watch.reminder_plan(_entry())}
        self.assertEqual(plan, {
            "stage_3d": datetime(2026, 12, 13, 20, tzinfo=BEIJING),
            "stage_last": datetime(2026, 12, 15, 20, tzinfo=BEIJING),
            "shop_open": datetime(2026, 12, 16, 20, tzinfo=BEIJING),
            "shop_last": datetime(2026, 12, 22, 20, tzinfo=BEIJING),
        })

    def test_only_the_latest_due_reminder_of_a_kind_goes_out(self) -> None:
        at = datetime(2026, 12, 15, 21, tzinfo=BEIJING)  # 监控停了几天，回来已是最后一晚
        pick, mark = maa_activity_watch.due_reminder(_entry(), [], at)
        self.assertEqual(pick, "stage_last")
        self.assertEqual(sorted(mark), ["stage_3d", "stage_last"])
        self.assertEqual(maa_activity_watch.due_reminder(_entry(), mark, at), (None, []))

    def test_nothing_is_sent_after_the_deadline_or_before_the_evening(self) -> None:
        sent: list[str] = []
        at = datetime(2026, 12, 16, 5, tzinfo=BEIJING)  # 关卡刚关，商店倒数要等到 20:00
        self.assertEqual(maa_activity_watch.due_reminder(_entry(), sent, at), (None, []))
        at = datetime(2026, 12, 16, 20, 15, tzinfo=BEIJING)
        self.assertEqual(maa_activity_watch.due_reminder(_entry(), ["stage_3d", "stage_last"], at)[0],
                         "shop_open")

    def test_each_reminder_is_sent_once_even_while_the_watch_is_idle(self) -> None:
        notices: list[tuple[str, str, str]] = []
        with tempfile.TemporaryDirectory() as raw, \
                patch.object(maa_activity_watch, "WATCH_PATH", Path(raw) / "watch.json"), \
                patch.object(maa_gamedata, "load_layout", side_effect=_layout), \
                patch.object(maa_activity_watch, "unfinished_codes", return_value=["DS-3", "DS-EX-1"]), \
                patch.object(maa_activity_watch, "_notify",
                             side_effect=lambda c, title, body, color, level="": notices.append((title, body, level))):
            state: dict = {"activity_key": "", "status": "idle"}
            at = datetime(2026, 12, 15, 20, 5, tzinfo=BEIJING)
            maa_activity_watch._deadline_reminders({}, state, at)
            maa_activity_watch._deadline_reminders({}, state, at + timedelta(minutes=15))
            saved = json.loads((Path(raw) / "watch.json").read_text(encoding="utf-8"))
        self.assertEqual(len(notices), 1)
        title, body, level = notices[0]
        self.assertIn("最后一晚", title)
        self.assertIn("DS-3、DS-EX-1", body)
        self.assertIn("商店兑换到 12-23 03:59", body)
        self.assertEqual(level, "timeSensitive")
        self.assertEqual(sorted(saved["reminders"]["act56side"]), ["stage_3d", "stage_last"])


class AdaptationPushTests(unittest.TestCase):
    def _push(self, state: dict, supported: list[str], unadapted: list[str]) -> list[str]:
        titles: list[str] = []
        adaptation = {"key": DS_KEY, "name": "星星不愿入睡", "supported": supported, "unadapted": unadapted}
        with tempfile.TemporaryDirectory() as raw, \
                patch.object(maa_activity_watch, "WATCH_PATH", Path(raw) / "watch.json"), \
                patch.object(maa_activity_watch, "_notify",
                             side_effect=lambda c, title, body, color, level="": titles.append(title)):
            maa_activity_watch._adaptation_push({}, state, adaptation, datetime(2026, 12, 3, tzinfo=BEIJING))
        return titles

    def test_each_new_batch_is_pushed_once(self) -> None:
        state = {"activity_key": DS_KEY, "adapted": []}
        self.assertEqual(self._push(state, [], ["DS-1", "DS-2"]), [])
        titles = self._push(state, ["DS-1"], ["DS-2"])
        self.assertEqual(titles, ["✅ MAA 新支持「星星不愿入睡」1 关"])
        self.assertEqual(self._push(state, ["DS-1"], ["DS-2"]), [])
        self.assertEqual(self._push(state, ["DS-1", "DS-2"], []), ["✅ MAA 已支持「星星不愿入睡」全部 2 关"])

    def test_an_activity_already_running_at_deploy_is_only_recorded(self) -> None:
        state = {"activity_key": DS_KEY}
        self.assertEqual(self._push(state, ["DS-1"], []), [])
        self.assertEqual(state["adapted"], ["DS-1"])


class ResourceCheckTests(unittest.TestCase):
    at = datetime(2026, 12, 2, 14, tzinfo=BEIJING)
    adaptation = {"unadapted": ["DS-1"]}

    def _check(self, state: dict, *, remote=("b" * 40, ""), local="a" * 40, gate="",
               online=False, update=None, at=None):
        notices: list[str] = []
        with patch.object(maa_upstream, "update_gate", return_value=gate), \
                patch.object(maa_activity_watch.maa_playcover, "game_is_online", return_value=(online, "")), \
                patch.object(maa_upstream, "resource_remote_head", return_value=remote) as head, \
                patch.object(maa_upstream, "resource_head", return_value=local), \
                patch.object(maa_upstream, "run_update", return_value=update or {"ok": True}) as run, \
                patch.object(maa_activity_watch, "_notify",
                             side_effect=lambda c, title, body, color, level="": notices.append(title)):
            pulled = maa_activity_watch._resource_check({}, state, self.adaptation, at or self.at)
        return pulled, head, run, notices

    def test_a_new_upstream_commit_pulls_core_and_resources_only(self) -> None:
        pulled, _head, run, _n = self._check({})
        self.assertTrue(pulled)
        self.assertEqual(run.call_args.args[1], "activity_watch")
        self.assertFalse(run.call_args.kwargs["include_cli"])

    def test_the_same_commit_pulls_nothing_and_waits_an_hour(self) -> None:
        state: dict = {}
        pulled, _head, run, _n = self._check(state, local="b" * 40)
        self.assertFalse(pulled)
        run.assert_not_called()
        _pulled, head, _run, _n = self._check(state, at=self.at + timedelta(minutes=30))
        head.assert_not_called()

    def test_nothing_is_checked_once_everything_is_adapted_or_a_session_is_near(self) -> None:
        with patch.object(maa_upstream, "resource_remote_head") as head:
            self.assertFalse(maa_activity_watch._resource_check({}, {}, {"unadapted": []}, self.at))
        head.assert_not_called()
        _pulled, head, _run, _n = self._check({}, gate="早场 08:00 就要开始了")
        head.assert_not_called()
        _pulled, head, _run, _n = self._check({}, online=True)
        head.assert_not_called()

    def test_failures_stay_quiet_until_six_hours(self) -> None:
        state: dict = {}
        for hours in range(0, 7):
            _p, _h, _r, notices = self._check(
                state, remote=("", "Could not resolve host"), at=self.at + timedelta(hours=hours))
            self.assertEqual(notices, [] if hours < 6 else ["⚠️ 游戏资源已连续 6 小时没更新成"])
        _p, _h, _r, notices = self._check(
            state, remote=("", "Could not resolve host"), at=self.at + timedelta(hours=7))
        self.assertEqual(notices, [])  # 同一原因只发一次
        self._check(state, local="b" * 40, at=self.at + timedelta(hours=8))
        self.assertNotIn("failing_since", state["resource_check"])

    def test_same_resource_commit_still_syncs_missing_dev_stage_nav(self) -> None:
        state: dict = {}
        with patch.object(
            maa_upstream, "sync_activity_stage_nav",
            return_value={"ok": True, "changed": True, "fetched": ["DS"], "pruned": [], "detail": ""},
        ) as sync:
            pulled, _head, run, _n = self._check(state, local="b" * 40)
        self.assertTrue(pulled)
        run.assert_not_called()
        sync.assert_called_once()


if __name__ == "__main__":
    unittest.main()
