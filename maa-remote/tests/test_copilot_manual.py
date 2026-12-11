"""抄作业手动模式（docs/specs/COPILOT_MANUAL_MODE.md）：作业代码、作业集排序、手动闸门、开打前核对界面。"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from typing import Any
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
import maa_skland  # noqa: E402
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


def ctx_with(pending: dict, codes=None, roster=None, ledger=None) -> dict:
    return {"pending": pending, "codes": list(codes or pending), "roster": roster, "notes": [], "ledger": ledger}


class ManualMarkTests(unittest.TestCase):
    def test_only_the_missing_difficulties_are_run(self) -> None:
        ctx = ctx_with({"DS-1": ["raid"], "DS-2": [], "DS-8": ["normal", "raid"]})
        raid_left = maa_action._manual_mark(job(1, "DS-1", modes=("normal", "raid")), ctx)
        self.assertEqual((raid_left["runs"], raid_left["cleared"]), (["raid"], False))
        done = maa_action._manual_mark(job(2, "DS-2"), ctx)
        self.assertEqual((done["runs"], done["cleared"]), ([], True))
        self.assertFalse(maa_action._manual_runnable(done))
        fresh = maa_action._manual_mark(job(3, "DS-8", modes=("normal", "raid")), ctx)
        self.assertEqual(fresh["runs"], ["normal", "raid"])

    def test_a_normal_only_job_cannot_cover_a_raid_only_stage(self) -> None:
        marked = maa_action._manual_mark(job(1, "DS-1"), ctx_with({"DS-1": ["raid"]}))
        self.assertEqual(marked["runs"], [])
        self.assertFalse(marked["cleared"])
        self.assertIn("突袭", marked["problem"])

    def test_stages_outside_the_activity_run_what_the_job_says(self) -> None:
        marked = maa_action._manual_mark(job(1, "1-7"), ctx_with({}))
        self.assertEqual((marked["runs"], marked["cleared"]), (["normal"], False))


class ManualHideGapsTests(unittest.TestCase):
    def test_jobs_short_on_operators_are_hidden_and_counted(self) -> None:
        ctx = ctx_with({}, roster={"chars": {}})
        shown, why = maa_action._manual_hide_gaps(
            [job(1, "DS-1"), job(2, "DS-2", perfect=False, gaps=["缺人"]), job(3, "DS-8", perfect=False, problem="作业已下架")], ctx)
        self.assertEqual(why, "")
        self.assertEqual([j["id"] for j in shown], [1, 3])  # 别的原因不能打的照旧列出
        self.assertIn("1 份作业练度不够", ctx["notes"][0])

    def test_all_short_is_refused_with_the_gaps(self) -> None:
        shown, why = maa_action._manual_hide_gaps([job(2, "DS-2", perfect=False, gaps=["蕾缪安 精英化2"])],
                                                  ctx_with({}, roster={"chars": {}}))
        self.assertEqual(shown, [])
        self.assertIn("蕾缪安", why)

    def test_no_roster_says_so(self) -> None:
        _shown, why = maa_action._manual_hide_gaps([job(2, "DS-2", perfect=False)], ctx_with({}))
        self.assertIn("练度数据", why)


class ManualAreaTests(unittest.TestCase):
    CODES = ["DS-1", "DS-2", "DS-EX-1", "DS-EX-2"]

    def area_options(self, pending: dict, jobs: dict, sets: list) -> tuple[list, list]:
        ctx = ctx_with(pending, self.CODES)
        marked = {i: maa_action._manual_mark(j, ctx) for i, j in jobs.items()}
        return maa_action._manual_area_options(sets, marked, ctx)

    @staticmethod
    def a_set(sid: int, ids: list) -> dict:
        return {"id": sid, "name": f"集{sid}", "creator": "", "description": "", "copilot_ids": ids}

    def test_cleared_areas_stay_listed_and_each_area_keeps_three_sets_that_finish_it(self) -> None:
        jobs = {
            1: job(1, "DS-1"), 2: job(2, "DS-2"),
            11: job(11, "DS-EX-1", modes=("normal", "raid"), views=50),
            12: job(12, "DS-EX-2", modes=("normal", "raid"), views=50),
            21: job(21, "DS-EX-1", modes=("normal", "raid"), views=10),
            22: job(22, "DS-EX-2", modes=("normal", "raid"), views=10),
            31: job(31, "DS-EX-1", modes=("normal", "raid"), views=99),
            32: job(32, "DS-EX-2", modes=("normal", "raid"), perfect=False, gaps=["缺人"], views=99),
            41: job(41, "DS-EX-1", modes=("normal", "raid"), views=5),
            42: job(42, "DS-EX-2", modes=("normal", "raid"), views=5),
        }
        sets = [self.a_set(1, [1, 2, 11, 12]), self.a_set(2, [21, 22]), self.a_set(3, [31, 32]), self.a_set(4, [41, 42])]
        pending = {"DS-1": [], "DS-2": [], "DS-EX-1": ["raid"], "DS-EX-2": ["normal", "raid"]}
        options, areas = self.area_options(pending, jobs, sets)
        self.assertEqual([a["key"] for a in areas], ["normal", "ex"])  # 普通全通也列出来，只是没有候选
        normal, ex = areas
        self.assertEqual((normal["done"], normal["todo"], normal["total"], normal["options"]), (2, 0, 2, []))
        self.assertEqual([s["clear_state"] for s in normal["stages"]], ["full", "full"])
        self.assertEqual([o["key"] for o in options], ["s1-ex", "s2-ex", "s4-ex"])  # 集 3 有一关练度不够
        self.assertEqual(ex["options"], ["s1-ex", "s2-ex", "s4-ex"])
        self.assertEqual((ex["done"], ex["todo"], ex["total"]), (0, 2, 2))
        self.assertEqual([(s["stage"], s["clear_state"], s["pending"]) for s in ex["stages"]],
                         [("DS-EX-1", "normal", ["raid"]), ("DS-EX-2", "none", ["normal", "raid"])])
        first = options[0]
        self.assertEqual(first["area"], "ex")
        self.assertEqual([j["stage"] for j in first["jobs"]], ["DS-EX-1", "DS-EX-2"])  # 只带本区的关
        self.assertEqual([j["runs"] for j in first["jobs"]], [["raid"], ["normal", "raid"]])
        self.assertEqual(first["selected"], [11, 12])
        self.assertEqual(first["runs_count"], 3)

    def test_each_area_caps_sets_at_five_by_views(self) -> None:
        jobs = {i: job(i, "DS-1", views=i * 10) for i in range(1, 8)}
        sets = [self.a_set(i, [i]) for i in range(1, 8)]
        options, areas = self.area_options({"DS-1": ["normal"]}, jobs, sets)
        self.assertEqual([o["key"] for o in options], ["s7-normal", "s6-normal", "s5-normal", "s4-normal", "s3-normal"])
        self.assertEqual(len(areas[0]["options"]), 5)

    def test_sets_that_pick_the_same_jobs_count_once(self) -> None:
        jobs = {1: job(1, "DS-1", views=9), 2: job(2, "DS-2", views=9), 3: job(3, "DS-1", views=1), 4: job(4, "DS-2", views=1)}
        sets = [self.a_set(1, [1, 2, 3]), self.a_set(2, [1, 2]), self.a_set(3, [3, 4])]
        options, _areas = self.area_options({"DS-1": ["normal"], "DS-2": ["normal"]}, jobs, sets)
        self.assertEqual([o["key"] for o in options], ["s2-normal", "s3-normal"])  # 一样的作业留小集子

    def test_cleared_stages_stay_listed_but_unticked(self) -> None:
        jobs = {1: job(1, "DS-1"), 2: job(2, "DS-2")}
        options, _areas = self.area_options({"DS-1": [], "DS-2": ["normal"]}, jobs, [self.a_set(1, [1, 2])])
        self.assertEqual([j["cleared"] for j in options[0]["jobs"]], [True, False])
        self.assertEqual(options[0]["selected"], [2])

    def test_an_area_no_set_can_finish_is_still_reported_with_no_options(self) -> None:
        jobs = {1: job(1, "DS-1")}
        options, areas = self.area_options({"DS-1": ["normal"], "DS-2": ["normal"]}, jobs, [self.a_set(1, [1])])
        self.assertEqual(options, [])
        self.assertEqual([(a["key"], a["options"]) for a in areas], [("normal", [])])

    def test_last_failed_comes_from_the_ledger(self) -> None:
        ledger = {"stages": {
            "DS-1": {"attempts": [{"outcome": "won"}, {"outcome": "lost"}]},
            "DS-2": {"attempts": [{"outcome": "lost"}, {"outcome": "won"}]},
            "DS-EX-1": {"attempts": [{"outcome": "lost"}]},
        }}
        ctx = ctx_with({"DS-1": ["normal"], "DS-2": ["normal"], "DS-EX-1": []}, ["DS-1", "DS-2", "DS-EX-1"],
                       ledger=ledger)
        _options, areas = maa_action._manual_area_options([], {}, ctx)
        flags = {s["stage"]: s["last_failed"] for a in areas for s in a["stages"]}
        self.assertEqual(flags, {"DS-1": True, "DS-2": False, "DS-EX-1": False})  # 全通了不再标失败


class StageLastFailedTests(unittest.TestCase):
    def test_only_a_pending_stage_whose_last_attempt_lost_counts(self) -> None:
        ledger = {"stages": {"DS-1": {"attempts": [{"outcome": "won"}, {"outcome": "unknown"}]},
                             "DS-2": {"attempts": [{"outcome": "lost"}, {"outcome": "won"}]},
                             "DS-3": {"attempts": []}, "DS-4": "garbage"}}
        self.assertTrue(maa_copilot.stage_last_failed(ledger, "DS-1", ["normal"]))
        self.assertFalse(maa_copilot.stage_last_failed(ledger, "DS-1", []))
        self.assertFalse(maa_copilot.stage_last_failed(ledger, "DS-2", ["raid"]))
        self.assertFalse(maa_copilot.stage_last_failed(ledger, "DS-3", ["normal"]))
        self.assertFalse(maa_copilot.stage_last_failed(ledger, "DS-4", ["normal"]))
        self.assertFalse(maa_copilot.stage_last_failed(ledger, "DS-9", ["normal"]))
        self.assertFalse(maa_copilot.stage_last_failed(None, "DS-1", ["normal"]))


class SklandSkinTests(unittest.TestCase):
    def test_the_current_skin_is_kept_next_to_the_old_fields(self) -> None:
        chars = maa_skland._normalize_chars([
            {"charId": "char_4247_oxi", "skinId": "char_4247_oxi@test#1", "level": 60, "evolvePhase": 2,
             "mainSkillLvl": 7, "skills": [{"specializeLevel": 3}], "equip": [], "rarity": 5},
            {"charId": "char_124_kroos", "level": 1},
        ], {"char_4247_oxi": {"name": "塔露拉"}})
        oxi = chars["char_4247_oxi"]
        self.assertEqual(oxi["skin_id"], "char_4247_oxi@test#1")
        self.assertEqual((oxi["name"], oxi["level"], oxi["elite"], oxi["skills"]), ("塔露拉", 60, 2, [3]))
        self.assertEqual(chars["char_124_kroos"]["skin_id"], "")


class JobOpersTests(unittest.TestCase):
    NAMES = {
        "德克萨斯": ["char_102_texas"], "塔露拉": ["char_4247_oxi"], "砾": ["char_237_gravel"],
        "黑角": ["char_500_noirc"], "能天使": ["char_103_angel"], "克洛丝": ["char_124_kroos"],
        "召唤物": ["token_10000_x"],
    }
    ROSTER = {"source": "skland", "chars": {
        "char_102_texas": {"elite": 2, "level": 70, "main_skill_lvl": 7, "skills": [3, 2], "module_levels": [1],
                           "skin_id": "char_102_texas#2"},
        "char_4247_oxi": {"elite": 2, "level": 60, "main_skill_lvl": 7, "skills": [0, 0, 0], "module_levels": [],
                          "skin_id": "char_4247_oxi@test#1"},
        "char_237_gravel": {"elite": 1, "level": 40, "main_skill_lvl": 4, "skills": [0]},
        "char_500_noirc": {"elite": 0, "level": 30, "main_skill_lvl": 1, "skills": []},
        "char_124_kroos": {"elite": 1, "level": 55, "main_skill_lvl": 7, "skills": [0, 0]},
    }}

    def setUp(self) -> None:
        item = patch.object(maa_copilot, "name_to_char_ids", lambda name, config: list(self.NAMES.get(name, [])))
        item.start()
        self.addCleanup(item.stop)

    def opers(self, content: dict, roster=ROSTER) -> list:
        return maa_copilot.evaluate_job_opers(content, roster, {})

    @staticmethod
    def op(name: str, skill=1, **req) -> dict:
        return {"name": name, "skill": skill, "requirements": req}

    def test_owned_unowned_short_and_unknown_operators(self) -> None:
        result = self.opers({"opers": [
            self.op("德克萨斯", skill=1, elite=2, level=60, skill_level=10),
            self.op("塔露拉", skill=2, skill_level=9, module=1),
            self.op("砾", elite=2, level=60),
            self.op("黑角", skill=1, skill_level=4),
            self.op("能天使"), self.op("新干员"), self.op("召唤物"),
        ]})
        self.assertEqual([(o["name"], o["state"], o["gap"]) for o in result], [
            ("德克萨斯", "ok", ""),
            ("塔露拉", "gap", "2 技能专精 2 模组 1"),
            ("砾", "gap", "精2 60"),
            ("黑角", "gap", "1 技能未解锁"),
            ("能天使", "missing", ""),
            ("新干员", "gap", "本地未收录"),
        ])  # 召唤物不列
        self.assertEqual((result[0]["char_id"], result[0]["skin_id"]), ("char_102_texas", "char_102_texas#2"))
        self.assertEqual(result[1]["skin_id"], "char_4247_oxi@test#1")
        self.assertEqual((result[4]["char_id"], result[4]["skin_id"]), ("char_103_angel", ""))
        self.assertEqual(result[5]["char_id"], "")

    def test_short_texts_for_level_and_plain_skill_levels(self) -> None:
        result = self.opers({"opers": [self.op("克洛丝", elite=1, level=60), self.op("砾", skill_level=7)]})
        self.assertEqual([o["gap"] for o in result], ["60级", "1 技能 7 级"])

    def test_operbox_snapshots_cannot_check_skills_or_modules(self) -> None:
        roster = dict(self.ROSTER, source=maa_copilot.OPERBOX_SOURCE)
        result = self.opers({"opers": [self.op("德克萨斯", skill_level=8, module=1)]}, roster)
        self.assertEqual((result[0]["state"], result[0]["gap"]), ("gap", "技能无法校验 模组无法校验"))

    def test_no_roster_marks_everyone_ok(self) -> None:
        result = self.opers({"opers": [self.op("能天使"), self.op("砾", elite=2)]}, None)
        self.assertEqual([(o["name"], o["char_id"], o["state"], o["gap"]) for o in result],
                         [("能天使", "char_103_angel", "ok", ""), ("砾", "char_237_gravel", "ok", "")])

    def test_a_group_lists_the_member_that_would_be_picked(self) -> None:
        satisfied = {"groups": [{"name": "先锋", "opers": [
            self.op("能天使"), self.op("砾", elite=2), self.op("德克萨斯")]}]}
        self.assertEqual([(o["name"], o["state"]) for o in self.opers(satisfied)], [("德克萨斯", "ok")])
        none_ok = {"groups": [{"opers": [self.op("砾", elite=2, level=80, skill_level=7), self.op("黑角", elite=1)]}]}
        self.assertEqual([(o["name"], o["gap"]) for o in self.opers(none_ok)], [("黑角", "精1")])  # 硬缺口最少的那位

    def test_the_same_operator_shows_once_with_the_worse_state(self) -> None:
        content = {"opers": [self.op("砾"), self.op("德克萨斯")],
                   "groups": [{"opers": [self.op("砾", elite=2)]}, {"opers": [self.op("砾", level=60)]}]}
        self.assertEqual([(o["name"], o["state"], o["gap"]) for o in self.opers(content)],
                         [("砾", "gap", "精2 60级"), ("德克萨斯", "ok", "")])

    def test_manual_jobs_carry_the_lineup(self) -> None:
        item = raw_item(9, "act56side_08")
        content = json.loads(item["content"])
        content["opers"] = [self.op("德克萨斯"), self.op("能天使")]
        item["content"] = json.dumps(content, ensure_ascii=False)
        result = maa_copilot.manual_job(item, INDEX, self.ROSTER, {})
        self.assertEqual([(o["name"], o["state"]) for o in result["opers"]],
                         [("德克萨斯", "ok"), ("能天使", "missing")])
        self.assertFalse(result["perfect"])


class ManualRosterTests(unittest.TestCase):
    def test_entering_the_page_reuses_the_local_roster(self) -> None:
        with patch.object(maa_copilot, "load_roster", return_value={"chars": {}}), \
                patch.object(maa_skland, "refresh_roster") as refresh:
            roster, note = maa_action._manual_roster(refresh=False)
        refresh.assert_not_called()
        self.assertEqual((roster, note), ({"chars": {}}, ""))

    def test_no_local_roster_or_a_forced_refresh_goes_to_skland(self) -> None:
        for refresh_flag, local in ((False, None), (True, {"chars": {}})):
            with patch.object(maa_copilot, "load_roster", return_value=local), \
                    patch.object(maa_skland, "refresh_roster") as refresh:
                maa_action._manual_roster(refresh=refresh_flag)
            refresh.assert_called_once()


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
            "codes": ["DS-1", "DS-2", "DS-8"], "pending": {"DS-1": [], "DS-2": ["normal", "raid"], "DS-8": ["normal"]},
            "notes": [],
            "activity": {"id": "act56side", "name": "星星不愿入睡"},
        }
        items = {
            1: raw_item(1, "act56side_01"), 2: raw_item(2, "act56side_02", difficulty=3),
            3: raw_item(3, "act99side_01"), 4: raw_item(4, "act56side_08"),
        }
        set_summary = {"id": 60038, "name": "DS 全套", "creator": "c", "description": "", "copilot_ids": [1, 2, 3]}
        self.match_sets = [{"id": 70001, "name": "DS 普通", "creator": "c", "description": "", "copilot_ids": [2, 4]}]
        self.searched: list[str] = []
        self.refresh_flags: list[bool] = []
        self.short_ids: set[int] = set()  # 当成练度不够的作业
        self.stage_items: list[dict] = []

        real_job = maa_copilot.manual_job

        def fake_job(item, index, roster, config):
            result = real_job(item, index, roster, config)
            result["perfect"] = not result["problem"] and result["id"] not in self.short_ids  # 当成练度都够
            return result

        def fake_context(config, refresh=True):
            self.refresh_flags.append(refresh)
            return dict(self.ctx, notes=[])

        def fake_sets(keyword):
            self.searched.append(keyword)
            return self.match_sets

        for item in (
            patch.object(maa_copilot, "PREVIEWS_DIR", self.previews),
            patch.object(maa_copilot, "ensure_private_dirs", lambda: None),
            patch.object(maa_copilot, "fetch_copilot_set", return_value=set_summary),
            patch.object(maa_copilot, "fetch_copilots_by_ids", lambda ids: {i: items[i] for i in ids if i in items}),
            patch.object(maa_copilot, "fetch_copilot_item", lambda i: items[i]),
            patch.object(maa_copilot, "manual_job", side_effect=fake_job),
            patch.object(maa_copilot, "search_copilot_sets", side_effect=fake_sets),
            patch.object(maa_copilot, "fetch_stage_copilots", lambda sid, code, config: list(self.stage_items)),
            patch.object(maa_action, "_manual_context", side_effect=fake_context),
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
        ok, message, result = maa_action.copilot_manual_start(data["token"], "s60038", "2")
        self.assertTrue(ok, message)
        self.assertEqual(self.dispatched, [result["token"]])
        state = json.loads((self.searches / f"{result['token']}.json").read_text(encoding="utf-8"))
        self.assertTrue(state["manual"])
        self.assertEqual(state["manual_kind"], "list")
        self.assertEqual([(e["stage"], e["mode"]) for e in state["entries"]],
                         [("DS-2", "normal"), ("DS-2", "raid")])
        self.assertEqual(state["targets"][0]["modes"], ["normal", "raid"])
        self.assertEqual({e["activity_key"] for e in state["entries"]}, {self.ctx["activity_key"]})

    def test_a_cleared_stage_is_refused(self) -> None:
        _, _, data = maa_action.copilot_manual_parse("s60038")
        ok, message, _ = maa_action.copilot_manual_start(data["token"], "s60038", "1", "2")
        self.assertFalse(ok)
        self.assertIn("已经打完", message)
        self.assertEqual(self.dispatched, [])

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
        self.assertIsNone(maa_action.dispatch_copilot_gui(["manual", "match", "--force"]))
        self.assertIsNone(maa_action.dispatch_copilot_gui(["manual", "stage"]))

    # --- 匹配：区、关卡网格、缓存 -----------------------------------------------------------

    def test_match_lists_areas_with_the_stage_grid_and_counts_runs(self) -> None:
        ok, message, data = maa_action.copilot_manual_match()
        self.assertTrue(ok, message)
        self.assertEqual(self.searched, ["星星不愿入睡"])
        self.assertEqual([o["key"] for o in data["options"]], ["s70001-normal"])
        self.assertEqual(data["options"][0]["runs_count"], 3)  # DS-2 普通 + 突袭、DS-8 普通
        self.assertTrue(all("opers" in j for j in data["options"][0]["jobs"]))
        area = data["areas"][0]
        self.assertEqual((area["key"], area["done"], area["todo"], area["total"]), ("normal", 1, 2, 3))
        self.assertEqual([(s["stage"], s["clear_state"]) for s in area["stages"]],
                         [("DS-1", "full"), ("DS-2", "none"), ("DS-8", "none")])
        self.assertTrue(data["cached_at"])
        self.assertEqual(self.refresh_flags, [False])  # 进页面用本地练度快照

    def test_a_second_match_reuses_the_cache_and_refresh_refetches(self) -> None:
        maa_action.copilot_manual_match()
        cache = self.previews / "manual-match-cache.json"
        self.assertEqual(cache.stat().st_mode & 0o777, 0o600)
        ok, _message, data = maa_action.copilot_manual_match()
        self.assertTrue(ok)
        self.assertEqual(len(self.searched), 1)  # 第二次没去作业站
        self.assertEqual([o["key"] for o in data["options"]], ["s70001-normal"])
        self.ctx["pending"] = dict(self.ctx["pending"], **{"DS-8": []})  # 通关状态每次现标
        _ok, _message, data = maa_action.copilot_manual_match()
        self.assertEqual(data["areas"][0]["done"], 2)
        self.assertEqual(len(self.searched), 1)
        reply = maa_action.dispatch_copilot_gui(["manual", "match", "--refresh"])
        self.assertTrue(reply is not None and reply[0])
        self.assertEqual(len(self.searched), 2)
        self.assertEqual(self.refresh_flags[-1], True)

    def test_the_cache_is_per_activity_and_expires(self) -> None:
        maa_action.copilot_manual_match()
        self.ctx["activity_key"] = "SideStory「别的活动」|XX"
        maa_action.copilot_manual_match()
        self.assertEqual(len(self.searched), 2)
        self.now = self.now + maa_action.MANUAL_MATCH_CACHE_TTL + maa_action.timedelta(seconds=1)
        maa_action.copilot_manual_match()
        self.assertEqual(len(self.searched), 3)

    def test_nothing_left_or_no_set_still_returns_the_grid(self) -> None:
        self.match_sets = []
        ok, message, data = maa_action.copilot_manual_match(refresh=True)
        self.assertTrue(ok, message)
        self.assertEqual(data["options"], [])
        self.assertEqual(len(data["areas"][0]["stages"]), 3)
        self.ctx["pending"] = {"DS-1": [], "DS-2": [], "DS-8": []}
        self.searched.clear()
        ok, message, data = maa_action.copilot_manual_match(refresh=True)
        self.assertTrue(ok, message)
        self.assertIn("都打完了", message)
        self.assertEqual(self.searched, [])  # 全通了不去作业站
        self.assertEqual([s["clear_state"] for s in data["areas"][0]["stages"]], ["full"] * 3)

    def test_no_activity_is_refused(self) -> None:
        self.ctx["activity"] = None
        ok, message, _data = maa_action.copilot_manual_match()
        self.assertFalse(ok)
        self.assertIn("没有开放的活动", message)

    # --- 单关候选 -------------------------------------------------------------------------

    def test_stage_lists_usable_jobs_first_then_short_ones_and_drops_broken_ones(self) -> None:
        self.stage_items = [
            raw_item(21, "act56side_02", difficulty=3), raw_item(22, "act56side_02"),
            raw_item(23, "act56side_02"), raw_item(24, "act56side_02", available=False),
            raw_item(25, "act56side_02"),
        ]
        self.short_ids = {23, 25}
        ok, message, data = maa_action.copilot_manual_stage("DS-2")
        self.assertTrue(ok, message)
        self.assertEqual((data["stage"], data["option"]), ("DS-2", "s0"))
        self.assertEqual([j["id"] for j in data["jobs"]], [22, 21, 25, 23])  # 已下架的 24 不列
        self.assertEqual(data["options"][0]["selected"], [22])
        self.assertTrue(all("opers" in j and "candidate" not in j for j in data["jobs"]))
        self.assertEqual(self.refresh_flags, [False])

    def test_stage_caps_total_jobs_at_five_with_usable_first(self) -> None:
        # 3 可用 + 4 缺练度 → 3 可用 + 2 缺练度（共 5 份）
        self.stage_items = [raw_item(i, "act56side_02") for i in range(1, 8)]
        self.short_ids = {4, 5, 6, 7}
        ok, message, data = maa_action.copilot_manual_stage("DS-2")
        self.assertTrue(ok, message)
        self.assertEqual([j["id"] for j in data["jobs"]], [3, 2, 1, 7, 6])
        # 6 可用 + 2 缺练度 → 仅保留前 5 份可用
        self.stage_items = [raw_item(i, "act56side_02") for i in range(1, 9)]
        self.short_ids = {7, 8}
        ok, message, data = maa_action.copilot_manual_stage("DS-2")
        self.assertTrue(ok, message)
        self.assertEqual([j["id"] for j in data["jobs"]], [6, 5, 4, 3, 2])

    def test_a_stage_job_starts_through_manual_start(self) -> None:
        self.stage_items = [raw_item(21, "act56side_02", difficulty=3), raw_item(23, "act56side_02")]
        self.short_ids = {23}
        reply = maa_action.dispatch_copilot_gui(["manual", "stage", "act56side_02"])
        assert reply is not None
        data = reply[2]
        ok, message, _ =maa_action.copilot_manual_start(data["token"], "s0", "23")
        self.assertFalse(ok)
        self.assertIn("练度不够", message)
        ok, message, result = maa_action.copilot_manual_start(data["token"], "s0", "21")
        self.assertTrue(ok, message)
        state = json.loads((self.searches / f"{result['token']}.json").read_text(encoding="utf-8"))
        self.assertEqual([(e["stage"], e["mode"]) for e in state["entries"]], [("DS-2", "normal"), ("DS-2", "raid")])
        self.assertEqual(self.dispatched, [result["token"]])

    def test_unknown_stage_and_fetch_failures_are_refused(self) -> None:
        ok, message, _ = maa_action.copilot_manual_stage("XX-9")
        self.assertFalse(ok)
        self.assertIn("找不到关卡 XX-9", message)
        with patch.object(maa_copilot, "fetch_stage_copilots", side_effect=RuntimeError("boom")):
            ok, message, _ = maa_action.copilot_manual_stage("DS-2")
        self.assertFalse(ok)
        self.assertIn("连不上作业站", message)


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
        self.assertEqual(maa_api.manual_start_argv({"token": "abcdefabcdef", "option": "s60038-ex"})[-1], "s60038-ex")
        for bad in (
            {**ok, "token": "../x"}, {**ok, "option": "s1;rm"}, {**ok, "option": "singles"},
            {**ok, "option": "s1-boss"}, {**ok, "job_ids": ["1"]},
            {**ok, "job_ids": [True]}, {**ok, "job_ids": [0]}, {**ok, "job_ids": list(range(1, 50))},
        ):
            self.assertIsNone(maa_api.manual_start_argv(bad), bad)

    def test_stage_arguments_are_checked_before_anything_runs(self) -> None:
        self.assertEqual(maa_api.manual_stage_argv({"stage": " DS-EX-3 "}), ["copilot", "manual", "stage", "DS-EX-3"])
        for bad in ({}, {"stage": ""}, {"stage": "  "}, {"stage": 3}, {"stage": "DS 1"}, {"stage": "DS-1\x00"},
                    {"stage": "A" * 33}):
            self.assertIsNone(maa_api.manual_stage_argv(bad), bad)


class ManualApiRouteTests(unittest.TestCase):
    def handler(self) -> tuple[Any, list, list]:
        calls: list = []
        sent: list = []
        handler: Any = object.__new__(maa_api._APIRequestHandler)
        ctx = type("Ctx", (), {"run_action": lambda _self, argv, timeout=None: calls.append((argv, timeout))
                               or {"ok": True}})()
        handler.server = type("Server", (), {"ctx": ctx})()
        handler._send_json = lambda status, payload: sent.append((int(status), payload))
        handler._send_error_json = lambda status, code, message: sent.append((int(status), code))
        return handler, calls, sent

    def test_match_passes_refresh_only_when_asked(self) -> None:
        handler, calls, _sent = self.handler()
        for body in ({}, {"refresh": False}, {"refresh": "yes"}, {"refresh": True}):
            maa_api._APIRequestHandler._handle_copilot_post(handler, "/api/v1/copilot/manual/match", body)
        self.assertEqual([argv for argv, _ in calls], [["copilot", "manual", "match"]] * 3
                         + [["copilot", "manual", "match", "--refresh"]])
        self.assertEqual({timeout for _, timeout in calls}, {maa_api.MANUAL_MATCH_TIMEOUT})

    def test_stage_route_runs_the_stage_command(self) -> None:
        handler, calls, sent = self.handler()
        self.assertTrue(maa_api._APIRequestHandler._handle_copilot_post(
            handler, "/api/v1/copilot/manual/stage", {"stage": "DS-1"}))
        self.assertEqual(calls, [(["copilot", "manual", "stage", "DS-1"], maa_api.MANUAL_ACTION_TIMEOUT)])
        maa_api._APIRequestHandler._handle_copilot_post(handler, "/api/v1/copilot/manual/stage", {"stage": "a b"})
        self.assertEqual(sent[-1], (400, "bad_args"))
        self.assertEqual(len(calls), 1)


class ManualClearStateTests(unittest.TestCase):
    """关卡网格的红白标（2026-12-11）：没有突袭的关普通打完是红标，白标只给突袭也通了的关。"""

    def test_a_cleared_stage_without_raid_is_red(self) -> None:
        ctx = ctx_with({"DS-1": [], "DS-2": ["normal"], "DS-EX-1": [], "DS-EX-2": ["raid"]})
        ctx["modes"] = {"DS-1": ["normal"], "DS-2": ["normal"],
                        "DS-EX-1": ["normal", "raid"], "DS-EX-2": ["normal", "raid"]}
        stages = maa_action._manual_area_stages(["DS-1", "DS-2", "DS-EX-1", "DS-EX-2"], ctx)
        self.assertEqual([(s["stage"], s["clear_state"], s["raid"]) for s in stages], [
            ("DS-1", "normal", False), ("DS-2", "none", False),
            ("DS-EX-1", "full", True), ("DS-EX-2", "normal", True),
        ])

    def test_raid_switched_off_never_shows_white(self) -> None:
        """突袭功能关掉时活动关也只要普通（`required_modes()`），打完同样是红标。"""
        self.assertEqual(maa_action._manual_clear_state([], ["normal"]), "normal")
        self.assertEqual(maa_action._manual_clear_state([], ["normal", "raid"]), "full")
        self.assertEqual(maa_action._manual_clear_state([]), "full")  # 没给模式：按旧口径


if __name__ == "__main__":
    unittest.main()
