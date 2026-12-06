"""抄作业手动模式（docs/specs/COPILOT_MANUAL_MODE.md）：作业代码、作业集排序、手动闸门、开打前核对界面。"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "tests"))

import _isolation  # noqa: E402
import _helpers  # noqa: E402
import maa_action  # noqa: E402
import maa_api  # noqa: E402
import maa_copilot  # noqa: E402
import maa_copilot_worker  # noqa: E402
from _helpers import BEIJING  # noqa: E402

_DEVICE_GUARDS: list = []
_MODULE_PATCHES: list = []

INDEX = {
    "codes": {"DS-1": "act56side_01", "DS-2": "act56side_02", "DS-8": "act56side_08"},
    "stages": {"act56side_01": "DS-1", "act56side_02": "DS-2", "act56side_08": "DS-8"},
}


def setUpModule() -> None:
    _DEVICE_GUARDS[:] = _isolation.guard_devices()
    _MODULE_PATCHES[:] = _helpers.start_module_patches()


def tearDownModule() -> None:
    _helpers.stop_patches(_MODULE_PATCHES)
    for item in reversed(_DEVICE_GUARDS):
        item.stop()
    _isolation.assert_shared_home_clean()


def raw_item(cid: int, stage_name: str, *, difficulty=None, available=True, minimum="") -> dict:
    content = {"stage_name": stage_name, "opers": [{"name": "某干员"}], "doc": {"title": f"作业{cid}"},
               "minimum_required": minimum}
    if difficulty is not None:
        content["difficulty"] = difficulty
    return {"id": cid, "uploader": "u", "views": cid, "available": available,
            "content": json.dumps(content, ensure_ascii=False)}


def job(cid: int, stage: str, *, perfect=True, problem="", modes=("normal",), gaps=(), views=1) -> dict:
    return {"id": cid, "title": f"作业{cid}", "uploader": "u", "stage": stage,
            "stage_id": INDEX["codes"].get(stage, ""), "modes": list(modes), "gaps": list(gaps),
            "soft_gaps": [], "perfect": perfect, "views": views, "problem": problem,
            "candidate": {"id": cid, "stage_name": INDEX["codes"].get(stage, stage)}}


class CopilotCodeTests(unittest.TestCase):
    def test_every_upstream_code_form_is_understood(self) -> None:
        cases = {
            "prts://s60038": ("set", 60038),
            "PRTS://S7": ("set", 7),
            "s12345": ("set", 12345),
            "prts://111480": ("copilot", 111480),
            "maa://42": ("copilot", 42),
            "  12345 \n": ("copilot", 12345),
        }
        for text, expected in cases.items():
            self.assertEqual(maa_copilot.parse_copilot_code(text), expected, text)

    def test_anything_else_is_not_a_code(self) -> None:
        for text in ("", "abc", "prts://x", "prts://", "maa://", "0", "s", "-5", "１２３", "DS-8", "prts://s1a"):
            self.assertIsNone(maa_copilot.parse_copilot_code(text), text)

    def test_difficulty_flags_follow_upstream(self) -> None:
        cases = {None: ["normal"], 0: ["normal"], 1: ["normal"], 2: ["raid"], 3: ["normal", "raid"], "x": ["normal"]}
        for flags, modes in cases.items():
            self.assertEqual(maa_copilot.difficulty_modes({"difficulty": flags}), modes, flags)


class ManualJobTests(unittest.TestCase):
    def test_a_job_resolves_its_stage_and_modes(self) -> None:
        result = maa_copilot.manual_job(raw_item(9, "act56side_08", difficulty=3), INDEX, None, {})
        self.assertEqual((result["stage"], result["stage_id"]), ("DS-8", "act56side_08"))
        self.assertEqual(result["modes"], ["normal", "raid"])
        self.assertEqual(result["problem"], "")
        self.assertFalse(result["perfect"])  # 没有练度数据：不知道够不够，不算完全满足
        self.assertEqual(result["candidate"]["id"], 9)

    def test_display_code_jobs_resolve_too(self) -> None:
        self.assertEqual(maa_copilot.manual_job(raw_item(1, "DS-1"), INDEX, None, {})["stage_id"], "act56side_01")

    def test_problems_are_spelled_out(self) -> None:
        unknown = maa_copilot.manual_job(raw_item(1, "act99side_01"), INDEX, None, {})
        self.assertIn("地图数据", unknown["problem"])
        delisted = maa_copilot.manual_job(raw_item(2, "DS-1", available=False), INDEX, None, {})
        self.assertEqual(delisted["problem"], "作业已下架")
        too_new = maa_copilot.manual_job(raw_item(3, "DS-1", minimum="v9.0.0"), INDEX, None,
                                         {"maa_core_version": "v6.23.3"})
        self.assertIn("v9.0.0", too_new["problem"])


class RankSetsTests(unittest.TestCase):
    def test_sets_that_open_more_uncleared_stages_come_first(self) -> None:
        jobs = {
            1: job(1, "DS-1"), 2: job(2, "DS-2"), 3: job(3, "DS-8"),
            4: job(4, "DS-1"), 5: job(5, "DS-2", perfect=False, gaps=["缺人"]),
            6: job(6, "1-7"),
        }
        sets = [
            {"id": 10, "name": "半套", "creator": "", "description": "", "copilot_ids": [4, 5]},
            {"id": 11, "name": "整套", "creator": "", "description": "", "copilot_ids": [1, 2, 3, 99]},
            {"id": 12, "name": "别的", "creator": "", "description": "", "copilot_ids": [6]},
        ]
        ranked = maa_copilot.rank_copilot_sets(sets, jobs, ["DS-1", "DS-2", "DS-8"], cleared={"DS-1"})
        self.assertEqual([r["set"]["id"] for r in ranked], [11, 10])  # 不涉及本期活动的丢掉
        self.assertEqual((ranked[0]["fresh"], ranked[0]["ready"]), (2, 3))
        self.assertEqual((ranked[1]["fresh"], ranked[1]["ready"]), (0, 1))
        self.assertNotIn("copilot_ids", ranked[0]["set"])


class ManualGateTests(unittest.TestCase):
    def setUp(self) -> None:
        self.now = datetime(2026, 12, 6, 19, 50, tzinfo=BEIJING)
        self.skip = False
        self.online = True
        target = datetime(2026, 12, 6, 20, 0, tzinfo=BEIJING)
        for item in (
            patch.object(maa_action.maa_common, "upcoming_sessions", lambda config, at: [("pm", target)]),
            patch.object(maa_action, "effective_plan", lambda at=None, phase="now": {"skip": self.skip}),
            patch.object(maa_action, "session_label", lambda config, phase: "晚场"),
            patch.object(maa_action, "is_run_locked", return_value=False),
            patch.object(maa_action.maa_upstream, "client_outdated_reason", return_value=""),
            patch.object(maa_action.maa_playcover, "game_is_online", lambda config: (self.online, "")),
        ):
            item.start()
            self.addCleanup(item.stop)

    def test_a_session_that_is_about_to_start_blocks_manual_mode(self) -> None:
        reason = maa_action.manual_dispatch_blocker({}, self.now)
        self.assertIn("晚场 就要开始了", reason)
        self.assertIn("跳过这一场", reason)

    def test_a_skipped_session_no_longer_blocks(self) -> None:
        self.skip = True
        self.assertEqual(maa_action.manual_dispatch_blocker({}, self.now), "")

    def test_manual_mode_needs_the_game_running(self) -> None:
        self.skip = True
        self.online = False
        self.assertIn("没有在运行", maa_action.manual_dispatch_blocker({}, self.now))


    def test_the_depot_window_only_blocks_when_depot_is_on(self) -> None:
        self.skip = True
        at_depot = datetime(2026, 12, 6, 4, 30, tzinfo=BEIJING)
        with patch.object(maa_action.maa_schedule, "depot_enabled", return_value=False):
            self.assertEqual(maa_action.manual_dispatch_blocker({}, at_depot), "")
        with patch.object(maa_action.maa_schedule, "depot_enabled", return_value=True):
            self.assertIn("清点仓库", maa_action.manual_dispatch_blocker({}, at_depot))


class ManualFlowTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.previews, self.searches = root / "previews", root / "searches"
        self.previews.mkdir()
        self.searches.mkdir()
        self.now = datetime(2026, 12, 6, 15, 0, tzinfo=BEIJING)
        self.blocker = ""
        self.dispatched: list[str] = []
        self.ctx = {
            "activity_key": "SideStory「星星不愿入睡」|DS", "prefix": "DS", "index": INDEX, "roster": None,
            "codes": ["DS-1", "DS-2", "DS-8"], "cleared": {"DS-1"}, "notes": [],
            "activity": {"id": "act56side", "name": "星星不愿入睡"},
        }
        items = {
            1: raw_item(1, "act56side_01"), 2: raw_item(2, "act56side_02", difficulty=3),
            3: raw_item(3, "act99side_01"),
        }
        set_summary = {"id": 60038, "name": "DS 全套", "creator": "c", "description": "", "copilot_ids": [1, 2, 3]}

        real_job = maa_copilot.manual_job

        def fake_job(item, index, roster, config):
            result = real_job(item, index, roster, config)
            result["perfect"] = not result["problem"]  # 当成练度都够
            return result

        for item in (
            patch.object(maa_copilot, "PREVIEWS_DIR", self.previews),
            patch.object(maa_copilot, "ensure_private_dirs", lambda: None),
            patch.object(maa_copilot, "fetch_copilot_set", return_value=set_summary),
            patch.object(maa_copilot, "fetch_copilots_by_ids", lambda ids: {i: items[i] for i in ids if i in items}),
            patch.object(maa_copilot, "fetch_copilot_item", lambda i: items[i]),
            patch.object(maa_copilot, "manual_job", side_effect=fake_job),
            patch.object(maa_action, "_manual_context", lambda config: dict(self.ctx, notes=[])),
            patch.object(maa_action, "manual_dispatch_blocker", lambda *a: self.blocker),
            patch.object(maa_action, "_upcoming_unskipped", return_value=None),
            patch.object(maa_action, "load_config", return_value={}),
            patch.object(maa_action, "now_beijing", lambda: self.now),
            patch.object(maa_action, "_search_path", lambda token: self.searches / f"{token}.json"),
            patch.object(maa_action, "dispatch_batch", side_effect=self.dispatched.append),
            patch.dict("os.environ", {"MAA_ACTION_SOURCE": "gui"}),
        ):
            item.start()
            self.addCleanup(item.stop)

    def test_a_set_code_lists_every_job_and_ticks_only_the_useful_ones(self) -> None:
        ok, message, data = maa_action.copilot_manual_parse("prts://s60038")
        self.assertTrue(ok, message)
        option = data["options"][0]
        self.assertEqual((option["key"], option["kind"]), ("s60038", "list"))
        self.assertEqual([j["id"] for j in option["jobs"]], [1, 2, 3])
        self.assertEqual(option["selected"], [2])  # DS-1 已通、第 3 份关卡不认识
        self.assertTrue(option["jobs"][0]["cleared"])
        self.assertNotIn("candidate", option["jobs"][0])  # 作业原文不下发给 App
        self.assertEqual(self.dispatched, [])

    def test_start_runs_the_ticked_jobs_and_adds_raid_where_the_job_says_so(self) -> None:
        _, _, data = maa_action.copilot_manual_parse("s60038")
        ok, message, result = maa_action.copilot_manual_start(data["token"], "s60038", "1", "2")
        self.assertTrue(ok, message)
        self.assertEqual(self.dispatched, [result["token"]])
        state = json.loads((self.searches / f"{result['token']}.json").read_text(encoding="utf-8"))
        self.assertTrue(state["manual"])
        self.assertEqual(state["manual_kind"], "list")
        self.assertEqual([(e["stage"], e["mode"]) for e in state["entries"]],
                         [("DS-1", "normal"), ("DS-2", "normal"), ("DS-2", "raid")])
        self.assertEqual({e["activity_key"] for e in state["entries"]}, {self.ctx["activity_key"]})

    def test_a_job_that_cannot_run_is_refused(self) -> None:
        _, _, data = maa_action.copilot_manual_parse("s60038")
        ok, message, _ = maa_action.copilot_manual_start(data["token"], "s60038", "3")
        self.assertFalse(ok)
        self.assertIn("不能打", message)
        self.assertEqual(self.dispatched, [])

    def test_blocked_start_writes_nothing(self) -> None:
        _, _, data = maa_action.copilot_manual_parse("s60038")
        self.blocker = "明日方舟没有在运行"
        ok, message, _ = maa_action.copilot_manual_start(data["token"], "s60038")
        self.assertFalse(ok)
        self.assertIn("没有在运行", message)
        self.assertEqual(list(self.searches.iterdir()), [])

    def test_a_single_code_runs_one_job_on_the_detail_page_difficulty(self) -> None:
        ok, message, data = maa_action.copilot_manual_parse("prts://2")
        self.assertTrue(ok, message)
        option = data["options"][0]
        self.assertEqual((option["key"], option["kind"], option["selected"]), ("c2", "single", [2]))
        ok, message, result = maa_action.copilot_manual_start(data["token"], "c2")
        self.assertTrue(ok, message)
        self.assertIn("突袭", message)  # 适配突袭的单份作业：提醒切难度再开一次
        state = json.loads((self.searches / f"{result['token']}.json").read_text(encoding="utf-8"))
        self.assertEqual([e["mode"] for e in state["entries"]], ["normal"])

    def test_not_a_code_is_refused_without_network(self) -> None:
        ok, _message, _ = maa_action.copilot_manual_parse("DS-8")
        self.assertFalse(ok)

    def test_manual_commands_are_gui_commands(self) -> None:
        self.assertIsNotNone(maa_action.dispatch_gui(["copilot", "manual", "parse", "nope"]))
        self.assertIsNone(maa_action.dispatch_gui(["copilot", "cancel", "abc"]))


class ManualWorkerTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.entry = {"stage": "DS-8", "stage_id": "act56side_08", "mode": "normal",
                      "candidate": {"id": 9, "stage_name": "act56side_08"}, "activity_key": "k"}
        self.progress = maa_copilot_worker.CopilotProgressFile(
            self.root / "p.json", run_id="r", phase="copilot-x", entries=[self.entry],
            started=datetime(2026, 12, 6, 15, 0, tzinfo=BEIJING),
        )
        self.results: list = []
        self.book = maa_copilot_worker._ManualBook(self.root / "r.log", self.progress, self.results)

    def test_wrong_screen_stops_before_touching_the_battle(self) -> None:
        state = {"manual_kind": "single", "screen": "关卡详情页（右下角有「开始行动」）"}
        with patch.object(maa_copilot_worker, "_run_tasks", return_value=(False, "超时")), \
                patch.object(maa_copilot_worker, "_fight_one") as fight:
            reason = maa_copilot_worker._manual_single({}, state, self.entry, {}, self.book)
        fight.assert_not_called()
        self.assertIn("请确认游戏界面是否在关卡详情页", reason)
        self.assertEqual(self.results[0]["outcome"], "skipped")

    def test_the_stage_on_screen_must_match_the_job(self) -> None:
        state = {"manual_kind": "single", "screen": "关卡详情页"}
        with patch.object(maa_copilot_worker, "_run_tasks", return_value=(True, "")), \
                patch.object(maa_copilot_worker, "_screen_text", return_value=["DS-7\t[1,1,1,1]"]), \
                patch.object(maa_copilot_worker, "_fight_one") as fight:
            reason = maa_copilot_worker._manual_single({}, state, self.entry, {}, self.book)
        fight.assert_not_called()
        self.assertIn("没认出关卡 DS-8", reason)

    def test_right_screen_fights_without_navigation(self) -> None:
        state = {"manual_kind": "single", "screen": "关卡详情页"}
        with patch.object(maa_copilot_worker, "_run_tasks", return_value=(True, "")), \
                patch.object(maa_copilot_worker, "_screen_text", return_value=["DS - 8\t[1,1,1,1]"]), \
                patch.object(maa_copilot_worker, "_fight_one", return_value=("won", "")) as fight, \
                patch.object(maa_copilot, "ensure_ledger", return_value=(maa_copilot.new_ledger("k"), "")), \
                patch.object(maa_copilot, "save_ledger") as save:
            reason = maa_copilot_worker._manual_single({}, state, self.entry, {}, self.book)
        self.assertEqual(reason, "")
        self.assertFalse(fight.call_args.kwargs["navigate"])
        self.assertEqual(self.results[0]["outcome"], "won")
        ledger = save.call_args.args[0]
        self.assertTrue(ledger["stages"]["DS-8"]["normal"])

    def test_a_list_only_runs_the_zone_on_screen(self) -> None:
        other = dict(self.entry, stage="DS-EX-1", stage_id="act56side_ex01")
        layout = {"stages": {"act56side_08": {"zone_id": "z1"}, "act56side_ex01": {"zone_id": "z2"}}}
        with patch.object(maa_copilot_worker, "_screen_text", return_value=["DS-8\t[1,1,1,1]"]), \
                patch.object(maa_copilot_worker.maa_gamedata, "load_layout", return_value=layout), \
                patch.object(maa_copilot_worker.maa_gamedata, "stage_info",
                             lambda lay, sid: lay["stages"].get(sid)):
            keep, off_page, problem = maa_copilot_worker._manual_list_split({}, [self.entry, other])
        self.assertEqual((keep, off_page, problem), ([self.entry], [other], ""))

    def test_the_game_must_be_running(self) -> None:
        state = {"token": "abcdefabcdef", "manual": True, "entries": [self.entry]}
        with patch.object(maa_copilot_worker.maa_action, "manual_blackout_reason", return_value=None), \
                patch.object(maa_copilot_worker.maa_action, "manual_depot_reason", return_value=None), \
                patch.object(maa_copilot_worker.maa_playcover, "game_is_online", return_value=(False, "")), \
                patch.object(maa_copilot_worker, "_set_status") as status, \
                patch.object(maa_copilot_worker.maa_notify, "notify") as notify:
            code = maa_copilot_worker._manual_run_locked(
                state, {}, at=datetime(2026, 12, 6, 15, 0, tzinfo=BEIJING), run_id="r")
        self.assertEqual(code, 1)
        self.assertEqual(status.call_args.args[2], "execution_failed")
        self.assertIn("没有在运行", notify.call_args.args[1])


class ManualApiArgsTests(unittest.TestCase):
    def test_start_arguments_are_checked_before_anything_runs(self) -> None:
        ok = {"token": "abcdefabcdef", "option": "s60038", "job_ids": [1, 2]}
        self.assertEqual(maa_api.manual_start_argv(ok),
                         ["copilot", "manual", "start", "abcdefabcdef", "s60038", "1", "2"])
        self.assertEqual(maa_api.manual_start_argv({"token": "abcdefabcdef", "option": "singles"})[-1], "singles")
        for bad in (
            {**ok, "token": "../x"}, {**ok, "option": "s1;rm"}, {**ok, "job_ids": ["1"]},
            {**ok, "job_ids": [True]}, {**ok, "job_ids": [0]}, {**ok, "job_ids": list(range(1, 50))},
        ):
            self.assertIsNone(maa_api.manual_start_argv(bad), bad)


if __name__ == "__main__":
    unittest.main()
