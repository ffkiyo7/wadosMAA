"""只读健康报告 `tools/health_report.py`（docs/PLAN_GUARDRAILS.md §5）的统计口径。

场次部分在临时目录里造 `runs/index.jsonl`；git 部分直接喂提交列表 / 历史，不起仓库。
"""

from __future__ import annotations

import contextlib
import io
import json
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "tests"))
sys.path.insert(0, str(ROOT / "tools"))

# 必须先于任何 scripts/ 模块：把 HOME 换成临时目录，碰真实 home / 外网当场炸。
import _isolation  # noqa: E402
import health_report  # noqa: E402
import maa_common  # noqa: E402

NOW = datetime(2026, 11, 27, 12, 0, tzinfo=health_report.BEIJING)


def tearDownModule() -> None:
    _isolation.assert_shared_home_clean()


def _row(day: int, status: str, **extra: object) -> dict:
    row = {
        "schema_version": 1,
        "id": f"2026-11-{day:02d}-am",
        "kind": "daily",
        "phase": "am",
        "started_at": f"2026-11-{day:02d}T08:00:00+08:00",
        "status": status,
        "failure": None,
        "retries": 0,
        "restarts": 0,
        "game_exits": 0,
        "rescue": None,
    }
    row.update(extra)
    return row


class RunIndexTests(unittest.TestCase):
    def setUp(self) -> None:
        raw = tempfile.TemporaryDirectory()
        self.addCleanup(raw.cleanup)
        self.home = Path(raw.name)
        self.path = self.home / health_report.RUN_INDEX_REL
        self.path.parent.mkdir(parents=True)

    def _write(self, lines: list) -> None:
        text = "".join((line if isinstance(line, str) else json.dumps(line)) + "\n" for line in lines)
        self.path.write_text(text, encoding="utf-8")

    def test_reads_leniently_like_maa_common(self) -> None:
        self._write([
            _row(26, "success"),
            "{坏行",
            "[1, 2]",
            _row(26, "success", schema_version=2),
            _row(26, "success", schema_version=True),
            {k: v for k, v in _row(25, "failed").items() if k != "schema_version"},
            "",
        ])
        index = health_report.read_run_index(self.path)
        self.assertTrue(index["exists"])
        self.assertEqual(len(index["rows"]), 2)
        self.assertEqual(index["bad_lines"], 2)
        self.assertEqual(index["newer_lines"], 2)

    def test_missing_index_is_empty_not_an_error(self) -> None:
        index = health_report.read_run_index(self.home / "nope.jsonl")
        self.assertEqual((index["exists"], index["rows"]), (False, []))

    def test_window_is_by_started_at_in_beijing_time(self) -> None:
        rows = [
            _row(26, "success"),
            _row(20, "success", started_at="2026-11-20T00:30:00+08:00"),  # 北京 11-20 00:30，在窗口里
            _row(19, "success", started_at="2026-11-19T15:59:00+00:00"),  # = 北京 11-19 23:59，窗口外
            _row(1, "success"),
            _row(26, "success", started_at="不是时间"),
            _row(26, "success", started_at=None),
        ]
        kept, older, untimed = health_report.in_window(rows, datetime(2026, 11, 20, tzinfo=health_report.BEIJING))
        self.assertEqual((len(kept), older, untimed), (2, 2, 2))

    def test_success_rate_leaves_skipped_out(self) -> None:
        rows = [
            _row(26, "success"),
            _row(26, "success"),
            _row(25, "failed", failure="task_failed"),
            _row(25, "failed", failure="proxy"),
            _row(25, "failed", failure="proxy"),
            _row(24, "cancelled"),
            _row(24, "skipped"),
            _row(24, "skipped"),
        ]
        stats = health_report.run_stats(rows)
        self.assertEqual(stats["total"]["counts"]["skipped"], 2)
        self.assertAlmostEqual(stats["total"]["success_rate"], 2 / 6)
        self.assertEqual(stats["failures"], {"proxy": 2, "task_failed": 1})

    def test_unstarted_sessions_count_as_failures_and_are_listed_apart(self) -> None:
        rows = [
            _row(26, "success", plan_card="ok"),
            _row(26, "success", phase="pm", plan_card="failed"),
            _row(25, "failed", failure="missed", plan_card="missed"),
            _row(25, "failed", phase="pm", failure="lock_conflict"),
            _row(24, "failed", failure="task_failed", plan_card="missed"),
            _row(24, "skipped", phase="pm", plan_card="failed"),
        ]
        stats = health_report.run_stats(rows)
        self.assertAlmostEqual(stats["total"]["success_rate"], 2 / 5)  # 错过、锁冲突都在分母里
        self.assertEqual(stats["unstarted"], {"missed": 1, "lock_conflict": 1})
        self.assertEqual(stats["plan_card_bad"], 3)  # 照跑了的才算，没开跑的已经单列
        text = "\n".join(health_report.render_runs({**stats, "index": "x", "exists": True, "since": NOW.isoformat(),
                                                    "rows_read": 6, "in_window": 6, "bad_lines": 0, "newer_lines": 0,
                                                    "out_of_window": 0, "untimed": 0, "limits": health_report.LIMITS}))
        self.assertIn("没开跑的定时场（错过 / 锁冲突 / 计划卡 / 崩溃）：missed 1、lock_conflict 1", text)
        self.assertIn("计划卡没跑成、日常照跑的场：3", text)

    def test_unstarted_failures_match_the_runtime(self) -> None:
        self.assertEqual(health_report.UNSTARTED_FAILURES, maa_common.UNSTARTED_FAILURES)

    def test_groups_by_kind_and_phase(self) -> None:
        rows = [
            _row(26, "success"),
            _row(26, "failed", phase="pm"),
            _row(26, "success", phase="now"),
            _row(25, "cancelled", kind="copilot", phase="copilot-2da2ac6987af", retries=None),
        ]
        groups = {(g["kind"], g["phase"]): g for g in health_report.run_stats(rows)["groups"]}
        self.assertEqual(list(groups), [("daily", "am"), ("daily", "pm"), ("daily", "now"), ("copilot", "batch")])
        self.assertEqual(groups[("daily", "pm")]["success_rate"], 0)
        self.assertEqual(groups[("copilot", "batch")]["counts"], {"cancelled": 1})

    def test_only_all_skipped_has_no_rate(self) -> None:
        self.assertIsNone(health_report.run_stats([_row(26, "skipped")])["total"]["success_rate"])

    def test_counts_runs_with_nonzero_recovery_fields_and_wiped_fights(self) -> None:
        rows = [
            _row(26, "success", retries=2, rescue="salvage"),
            _row(26, "success", restarts=1, game_exits=None),
            _row(25, "failed", game_exits=1, fights=[
                {"stage": "OS-7", "times": 0, "wiped": True},
                {"stage": "1-7", "times": 3, "wiped": False},
            ]),
            _row(24, "success", fights="坏值"),
        ]
        stats = health_report.run_stats(rows)
        self.assertEqual(stats["flags"], {"retries": 1, "restarts": 1, "game_exits": 1, "rescue": 1})
        self.assertEqual(stats["wiped"], [{"run": "2026-11-25-am", "stage": "OS-7", "times": 0}])

    def test_run_section_end_to_end(self) -> None:
        self._write([
            _row(26, "success"),
            _row(25, "failed", failure="proxy"),
            _row(1, "failed", failure="old"),  # 超出 7 天
            "{坏行",
            _row(26, "success", schema_version=9),
        ])
        section = health_report.run_section(self.home, 7, NOW)
        self.assertEqual(section["rows_read"], 3)
        self.assertEqual((section["in_window"], section["out_of_window"]), (2, 1))
        self.assertEqual((section["bad_lines"], section["newer_lines"]), (1, 1))
        self.assertEqual(section["failures"], {"proxy": 1})
        self.assertIn("#74 上线起才进索引", section["limits"])


class HomeTests(unittest.TestCase):
    def test_refuses_legacy_hermes_home(self) -> None:
        legacy = str(Path.home() / ".hermes")
        with self.assertRaises(health_report.HomeError):
            health_report.resolve_home(legacy, env={})
        with self.assertRaises(health_report.HomeError):
            health_report.resolve_home("", env={"WADOS_MAA_HOME": legacy})
        with self.assertRaises(health_report.HomeError):
            health_report.resolve_home("", env={"HERMES_HOME": legacy + "/"})

    def test_resolution_order(self) -> None:
        env = {"WADOS_MAA_HOME": "/tmp/a", "HERMES_HOME": "/tmp/b"}
        self.assertEqual(health_report.resolve_home("/tmp/c", env=env), Path("/tmp/c"))
        self.assertEqual(health_report.resolve_home("", env=env), Path("/tmp/a"))
        self.assertEqual(health_report.resolve_home("", env={"HERMES_HOME": "/tmp/b"}), Path("/tmp/b"))
        self.assertEqual(health_report.resolve_home("", env={}), Path.home() / ".wados-maa")

    def test_main_exits_2_on_legacy_home(self) -> None:
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            code = health_report.main(["--home", str(Path.home() / ".hermes")])
        self.assertEqual(code, 2)
        self.assertIn("~/.hermes", err.getvalue())


class CommitTests(unittest.TestCase):
    def test_commit_type(self) -> None:
        self.assertEqual(health_report.commit_type("fix: 修好了"), "fix")
        self.assertEqual(health_report.commit_type("chore(deps): bump"), "chore")
        self.assertEqual(health_report.commit_type("feat!: 大改"), "feat")
        self.assertIsNone(health_report.commit_type("拖边缩放主窗口时不会再伸到 Dock 下面"))
        self.assertIsNone(health_report.commit_type("fix：全角冒号不算"))

    def test_parse_log(self) -> None:
        text = (
            "\x1eaaa\x1f2026-11-27T10:00:00+08:00\x1ffix: 一\n\nmaa-remote/scripts/x.py\nHANDOFF.md\n"
            "\x1ebbb\x1f2026-11-26T10:00:00+08:00\x1fdocs: 二\n"
        )
        commits = health_report.parse_log(text)
        self.assertEqual([c["sha"] for c in commits], ["aaa", "bbb"])
        self.assertEqual(commits[0]["files"], ["maa-remote/scripts/x.py", "HANDOFF.md"])
        self.assertEqual(commits[1]["files"], [])

    def test_areas_new_and_legacy_layout(self) -> None:
        areas = health_report.commit_areas
        self.assertEqual(areas(["maa-remote/a.py", "ios/b.swift", "HANDOFF.md"]), ["ios", "maa-remote", "其他"])
        self.assertEqual(areas(["scripts/maa_daily.py", "docs/DEV_GUIDE.md"]), ["maa-remote"])  # 合仓前
        self.assertEqual(areas(["MeoAsstMac/App.swift", "README.md"]), ["gui"])
        self.assertEqual(areas(["docs/x.md"]), ["其他"])
        self.assertEqual(areas([]), ["其他"])

    def test_fix_ratio_and_breakdown(self) -> None:
        commits = [
            {"subject": "fix: a", "files": ["maa-remote/x.py"]},
            {"subject": "fix: b", "files": ["gui/x.swift", "maa-remote/y.py"]},
            {"subject": "feat: c", "files": ["ios/x.swift"]},
            {"subject": "refactor: d", "files": ["shared/x.swift"]},
            {"subject": "docs: e", "files": ["HANDOFF.md"]},
            {"subject": "没有前缀", "files": ["gui/z.swift"]},
        ]
        stats = health_report.commit_stats(commits)
        self.assertEqual(stats["total"], 6)
        self.assertEqual(stats["by_type"]["无前缀"], 1)
        self.assertAlmostEqual(stats["fix_ratio"], 2 / 4)
        self.assertEqual(stats["by_area"]["maa-remote"]["by_type"], {"fix": 2})
        self.assertEqual(stats["by_area"]["gui"]["total"], 2)
        self.assertAlmostEqual(stats["by_area"]["gui"]["fix_ratio"], 1.0)
        self.assertIsNone(stats["by_area"]["其他"]["fix_ratio"])

    def test_no_commits_has_no_ratio(self) -> None:
        self.assertIsNone(health_report.commit_stats([])["fix_ratio"])


class GuardrailTests(unittest.TestCase):
    def test_baseline_counts(self) -> None:
        data = {
            "imports": {"upward": ["a -> b"], "cycles": [["a", "b"], ["c", "d"]]},
            "writers": {"files": {"x": ["a", "b"]}, "write_sites": {"m.f": ["y"]}},
            "invariants": {"missing_tests": ["1", "3"]},
            "complexity": "坏值",
        }
        self.assertEqual(
            health_report.baseline_counts(data), {"imports": 3, "writers": 1, "invariants": 2, "complexity": 0}
        )

    def test_last_shrink_is_the_latest_decrease(self) -> None:
        def counts(imports: int, complexity: int) -> dict:
            return {"imports": imports, "writers": 5, "invariants": 14, "complexity": complexity}

        history = [
            ({"short": "a"}, counts(8, 72)),
            ({"short": "b"}, counts(7, 72)),
            ({"short": "c"}, counts(7, 75)),  # 变大不算缩小
            ({"short": "d"}, counts(6, 74)),
            ({"short": "e"}, counts(6, 74)),
        ]
        last = health_report.last_shrinks(history)
        self.assertEqual(last["imports"], {"short": "d"})
        self.assertEqual(last["complexity"], {"short": "d"})
        self.assertIsNone(last["writers"])

    def test_table_change_ignores_comments_and_finds_latest_edit(self) -> None:
        v1 = 'LAYERS = {"a": 0}\nOPS_LAYER = 4\nPER_RUN_FILE = "x"\nCOMPLEXITY_LIMIT = 15\n'
        v2 = "# 只加注释\n" + v1 + "\ndef unrelated():\n    return 1\n"
        v3 = v2.replace('{"a": 0}', '{"a": 0, "b": 1}')
        history = [({"short": "c1"}, health_report.table_fingerprints(v1)),
                   ({"short": "c2"}, health_report.table_fingerprints(v2)),
                   ({"short": "c3"}, health_report.table_fingerprints(v3)),
                   ({"short": "c4"}, health_report.table_fingerprints("坏 python ("))]
        last = health_report.last_changes(history)
        self.assertEqual(last["层表"], {"short": "c3"})
        self.assertEqual(last["豁免表"], {"short": "c1"})
        self.assertEqual(last["复杂度阈值"], {"short": "c1"})

    def test_commit_text(self) -> None:
        self.assertEqual(health_report.commit_text(None), "无")
        text = health_report.commit_text({"short": "abc1234", "date": "2026-11-27T07:51:00+00:00", "subject": "test: x"})
        self.assertEqual(text, "`abc1234` 11-27 15:51 test: x")


class RenderTests(unittest.TestCase):
    def test_markdown_and_json_from_the_same_report(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            home = Path(raw)
            index = home / health_report.RUN_INDEX_REL
            index.parent.mkdir(parents=True)
            index.write_text(json.dumps(_row(26, "running")) + "\n", encoding="utf-8")
            report = health_report.build_report(home, 30, NOW)
        text = health_report.render_markdown(report)
        for heading in ("## 1. 护栏余量", "## 2. 场次", "## 3. fix 占比", "层表", "豁免表", "局限", "没结束"):
            self.assertIn(heading, text)
        json.dumps(report, ensure_ascii=False)  # 能序列化
        self.assertEqual(report["runs"]["total"]["counts"], {"running": 1})

    def test_missing_index_renders(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            section = health_report.run_section(Path(raw), 30, NOW)
        lines = health_report.render_runs(section)
        self.assertIn("索引文件不存在或读不了。", lines)

    def test_window_start_is_now_minus_days(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            section = health_report.run_section(Path(raw), 3, NOW)
        self.assertEqual(section["since"], (NOW - timedelta(days=3)).isoformat(timespec="minutes"))


if __name__ == "__main__":
    unittest.main()
