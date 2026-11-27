"""结构护栏（docs/PLAN_GUARDRAILS.md）：现状必须和 `tests/structure_baseline.json` 一致。

- 新增违规 → 红，报错写明哪一行、违反哪条、怎么改；修好了却没删白名单 → 红，报错给出改好的那一行。
- 分析器在 `tools/structure.py`，只读源码，不 import `scripts/` 模块。
- 后半是分析器自己的单测：在临时目录里造小源码树，确认每类违规都红、报错有用。
"""

from __future__ import annotations

import sys
import tempfile
import textwrap
import unittest
from pathlib import Path
from typing import Dict, List

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "tests"))
sys.path.insert(0, str(ROOT / "tools"))

import _isolation  # noqa: E402
import structure  # noqa: E402

PROJECT = structure.Project(ROOT)


def tearDownModule() -> None:
    _isolation.assert_shared_home_clean()


def _fail_on(test: unittest.TestCase, errors: List[str]) -> None:
    if errors:
        test.fail(f"结构护栏 {len(errors)} 处不过：\n\n" + "\n\n".join(errors))


class StructureGuardTests(unittest.TestCase):
    """真代码 vs 白名单。"""

    @classmethod
    def setUpClass(cls) -> None:
        cls.baseline = structure.load_baseline(ROOT)

    def test_imports_only_go_down_the_layers_and_never_form_new_cycles(self) -> None:
        _fail_on(self, structure.check_imports(PROJECT, self.baseline))

    def test_each_state_file_has_one_writer(self) -> None:
        _fail_on(self, structure.check_writers(PROJECT, self.baseline))

    def test_every_invariant_names_a_real_test(self) -> None:
        _fail_on(self, structure.check_invariants(PROJECT, self.baseline))

    def test_function_complexity_and_length_only_go_down(self) -> None:
        _fail_on(self, structure.check_complexity(PROJECT, self.baseline))

    def test_the_baseline_never_grows_past_main(self) -> None:
        main, reason = structure.load_main_baseline(ROOT)
        if main is None:
            self.skipTest(f"拿不到 main 上的白名单，跳过这一条：{reason}")
        _fail_on(self, structure.baseline_growth(self.baseline, main))

    def test_the_baseline_file_is_in_canonical_form(self) -> None:
        text = (ROOT / structure.BASELINE_REL).read_text(encoding="utf-8")
        self.assertEqual(
            text,
            structure.dump_baseline(self.baseline),
            "白名单格式要一条一行（报错给出的行才能直接粘）：按 structure.dump_baseline() 的格式写",
        )


# ---------------------------------------------------------------------------
# 分析器自测
# ---------------------------------------------------------------------------

TEST_LAYERS = {"low": 0, "mid": 2, "high": 3, "top": 4}


class _TreeCase(unittest.TestCase):
    """在临时目录里造一棵 `scripts/` + `daemon/` + `deploy.py` 的小源码树。"""

    def make_tree(self, files: Dict[str, str], layers: Dict[str, int] | None = None) -> structure.Project:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        for rel, body in files.items():
            path = root / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(textwrap.dedent(body), encoding="utf-8")
        return structure.Project(root, layers=TEST_LAYERS if layers is None else layers)

    def assertOneError(self, errors: List[str], *needles: str) -> str:
        self.assertEqual(len(errors), 1, "\n\n".join(errors))
        for needle in needles:
            self.assertIn(needle, errors[0])
        return errors[0]


def _imports_baseline(upward: List[str] | None = None, cycles: List[List[str]] | None = None) -> dict:
    return {"imports": {"initial": 0, "upward": upward or [], "cycles": cycles or []}}


class ImportAnalyzerTests(_TreeCase):
    def test_a_clean_tree_passes(self) -> None:
        project = self.make_tree({
            "scripts/low.py": "import os\n",
            "scripts/mid.py": "import low\nfrom low import x\n",
            "scripts/top.py": "import mid\nimport high\n",
            "scripts/high.py": "import mid\n",
            "daemon/ops.py": "import top\n",
            "deploy.py": "import low\n",
        })
        self.assertEqual(structure.check_imports(project, _imports_baseline()), [])

    def test_an_upward_import_is_red_with_the_line_and_the_fix(self) -> None:
        project = self.make_tree({
            "scripts/low.py": "import os\n\n\ndef f():\n    import high\n    return high\n",
            "scripts/mid.py": "",
            "scripts/high.py": "",
            "scripts/top.py": "",
        })
        error = self.assertOneError(
            structure.check_imports(project, _imports_baseline()),
            "上行 import",
            "scripts/low.py:5 import high（函数内延迟 import）",
            "L0 基础",
            "L3 流程",
            "改法",
        )
        self.assertIn("别往白名单里加", error)

    def test_type_checking_imports_count_for_direction_but_not_for_cycles(self) -> None:
        project = self.make_tree({
            "scripts/low.py": "from typing import TYPE_CHECKING\nif TYPE_CHECKING:\n    import mid\n",
            "scripts/mid.py": "import low\n",
            "scripts/high.py": "",
            "scripts/top.py": "",
        })
        errors = structure.check_imports(project, _imports_baseline())
        self.assertOneError(errors, "上行 import", "scripts/low.py:3 import mid（if TYPE_CHECKING）")
        self.assertNotIn("导入环", errors[0])
        self.assertEqual(structure.check_imports(project, _imports_baseline(upward=["low -> mid"])), [])

    def test_a_new_cycle_is_red_and_lists_its_edges(self) -> None:
        project = self.make_tree({
            "scripts/low.py": "",
            "scripts/mid.py": "",
            "scripts/high.py": "import top\n",
            "scripts/top.py": "def f():\n    import high\n",
        })
        baseline = _imports_baseline(upward=["high -> top"])
        self.assertOneError(
            structure.check_imports(project, baseline),
            "导入环",
            "high, top",
            "scripts/high.py:1 import top",
            "scripts/top.py:2 import high（函数内延迟 import）",
            "改法",
        )
        baseline = _imports_baseline(upward=["high -> top"], cycles=[["high", "top"]])
        self.assertEqual(structure.check_imports(project, baseline), [])

    def test_pulling_a_new_module_into_an_old_cycle_is_red(self) -> None:
        project = self.make_tree({
            "scripts/low.py": "",
            "scripts/mid.py": "import high\n",
            "scripts/high.py": "import top\n",
            "scripts/top.py": "import high\nimport mid\n",
        })
        baseline = _imports_baseline(upward=["high -> top", "mid -> high"], cycles=[["high", "top"]])
        self.assertOneError(structure.check_imports(project, baseline), "把 mid 拉进了白名单里的旧环")

    def test_joining_two_old_cycles_names_the_joining_import(self) -> None:
        project = self.make_tree({
            "scripts/low.py": "import mid\n",
            "scripts/mid.py": "import low\nimport high\n",
            "scripts/high.py": "import top\n",
            "scripts/top.py": "import high\nimport low\n",
        })
        baseline = _imports_baseline(
            upward=["high -> top", "low -> mid", "mid -> high"],
            cycles=[["high", "top"], ["low", "mid"]],
        )
        error = self.assertOneError(
            structure.check_imports(project, baseline),
            "把白名单里的几个旧环连成了一个",
            "scripts/mid.py:2 import high",
            "scripts/top.py:2 import low",
        )
        self.assertNotIn("scripts/high.py:1 import top", error)

    def test_a_module_missing_from_the_layer_table_is_red(self) -> None:
        project = self.make_tree({
            "scripts/low.py": "",
            "scripts/mid.py": "",
            "scripts/high.py": "",
            "scripts/top.py": "",
            "scripts/brand_new.py": "import low\n",
        })
        self.assertOneError(
            structure.check_imports(project, _imports_baseline()),
            "新模块先定层",
            "scripts/brand_new.py",
            "用户放行",
        )

    def test_ops_scripts_sit_on_the_top_layer(self) -> None:
        project = self.make_tree({
            "scripts/low.py": "def f():\n    import deploy\n",
            "scripts/mid.py": "",
            "scripts/high.py": "",
            "scripts/top.py": "",
            "deploy.py": "import top\n",
        })
        self.assertOneError(
            structure.check_imports(project, _imports_baseline()),
            "low（L0 基础）import 了 deploy（L4 入口与服务）",
        )

    def test_a_fixed_upward_import_makes_its_entry_stale(self) -> None:
        project = self.make_tree({
            "scripts/low.py": "",
            "scripts/mid.py": "",
            "scripts/high.py": "",
            "scripts/top.py": "",
        })
        self.assertOneError(
            structure.check_imports(project, _imports_baseline(upward=["mid -> high"])),
            "白名单过期",
            "imports.upward",
            '删掉这一行：\n    "mid -> high"',
        )

    def test_a_shrunk_cycle_gives_the_replacement_line(self) -> None:
        project = self.make_tree({
            "scripts/low.py": "",
            "scripts/mid.py": "",
            "scripts/high.py": "import top\n",
            "scripts/top.py": "import high\n",
        })
        baseline = _imports_baseline(upward=["high -> top"], cycles=[["high", "mid", "top"]])
        self.assertOneError(
            structure.check_imports(project, baseline),
            "白名单过期",
            '["high", "mid", "top"]\n  改成\n    ["high", "top"]',
        )


COMMON = """\
from pathlib import Path

WADOS_MAA_HOME = resolve_home()
STATE_DIR = WADOS_MAA_HOME / "state" / "maa"
PLAN_PATH = STATE_DIR / "plan.json"
CONFIG_PATH = STATE_DIR / "config.json"
RUN_LOCK_PATH = STATE_DIR / "run.lock"
RUNS_DIR = STATE_DIR / "runs"


def atomic_write_json(path, value):
    with open(path, "w") as handle:
        handle.write(str(value))


def update_config(value):
    atomic_write_json(CONFIG_PATH, value)


def run_lock():
    with RUN_LOCK_PATH.open("a+") as handle:
        return handle
"""


def _writers_baseline(files: dict | None = None, sites: dict | None = None) -> dict:
    return {"writers": {"initial": 0, "files": files or {}, "write_sites": sites or {}}}


class WriterAnalyzerTests(_TreeCase):
    LAYERS = {"maa_common": 0, "maa_copilot": 2, "maa_daily": 3, "maa_action": 4}

    def tree(self, **scripts: str) -> structure.Project:
        files = {"scripts/maa_common.py": COMMON}
        files.update({f"scripts/{name}.py": body for name, body in scripts.items()})
        for name in self.LAYERS:
            files.setdefault(f"scripts/{name}.py", "")
        return self.make_tree(files, layers=self.LAYERS)

    def test_path_constants_are_followed_across_modules(self) -> None:
        project = self.tree(
            maa_copilot="""\
            from maa_common import STATE_DIR, atomic_write_json
            COPILOT_DIR = STATE_DIR / "copilot"
            CARD_PATH = COPILOT_DIR / "card.json"
            """,
            maa_action="""\
            import maa_common
            import maa_copilot


            def card(state):
                target = maa_copilot.CARD_PATH
                maa_common.atomic_write_json(target, state)


            def search(token, state):
                maa_common.atomic_write_json(_search_path(token), state)


            def other(path=maa_common.PLAN_PATH):
                with open(path, "w") as handle:
                    handle.write("")
            """,
        )
        targets = {site.site_key: site.target for site in structure.write_sites(project)}
        self.assertEqual(targets["maa_action.card"], "state/maa/copilot/card.json")
        self.assertEqual(targets["maa_action.search"], "state/maa/copilot/searches/<token>.json")
        self.assertEqual(targets["maa_action.other"], "state/maa/plan.json")
        self.assertEqual(targets["maa_common.update_config"], "state/maa/config.json")
        self.assertNotIn("maa_common.atomic_write_json", targets)  # 原语自己的实现不算
        self.assertEqual(structure.check_writers(project, _writers_baseline()), [])

    def test_a_second_writer_is_red_with_both_sites_and_the_fix(self) -> None:
        project = self.tree(
            maa_daily="""\
            from maa_common import CONFIG_PATH, atomic_write_json


            def patch_config(cfg):
                atomic_write_json(CONFIG_PATH, cfg)
            """,
        )
        error = self.assertOneError(
            structure.check_writers(project, _writers_baseline()),
            "多写入方：state/maa/config.json",
            "现在有 2 个模块直接写（maa_common, maa_daily）",
            "scripts/maa_daily.py:5 maa_daily.patch_config() atomic_write_json",
            "scripts/maa_common.py:17 maa_common.update_config() atomic_write_json",
            "一个状态文件只许一个模块写",
            "改法",
        )
        self.assertIn("别往白名单里加", error)
        baseline = _writers_baseline(files={"state/maa/config.json": ["maa_common", "maa_daily"]})
        self.assertEqual(structure.check_writers(project, baseline), [])
        baseline = _writers_baseline(files={"state/maa/config.json": ["maa_common", "maa_copilot"]})
        errors = structure.check_writers(project, baseline)
        self.assertIn("白名单里是 maa_common, maa_copilot，新增了 maa_daily", errors[0])

    def test_an_unrecognised_write_must_be_declared_and_the_declaration_counts(self) -> None:
        project = self.tree(
            maa_daily="""\
            import maa_common


            class Progress:
                def write(self):
                    self.path.write_text("{}")
            """,
        )
        self.assertOneError(
            structure.check_writers(project, _writers_baseline()),
            "登记这个写入点写的是哪个文件",
            "scripts/maa_daily.py:6 maa_daily.Progress.write() Path.write_text",
            'writers.write_sites 里加一行',
            '"maa_daily.Progress.write": ["state/maa/<文件>.json"]',
        )
        self.assertEqual(
            structure.check_writers(project, _writers_baseline(sites={"maa_daily.Progress.write": ["state/maa/runs/<run_id>.progress.json"]})),
            [],
        )
        # 声明的结果照样受「一个文件一个写入方」约束。
        self.assertOneError(
            structure.check_writers(project, _writers_baseline(sites={"maa_daily.Progress.write": ["state/maa/config.json"]})),
            "多写入方：state/maa/config.json",
            "→ state/maa/config.json",
        )
        self.assertOneError(
            structure.check_writers(project, _writers_baseline(sites={"maa_daily.Progress.write": ["?"]})),
            "没写清文件",
        )

    def test_locks_per_run_artifacts_temp_dirs_and_ops_scripts_are_exempt(self) -> None:
        project = self.tree(
            maa_daily="""\
            import os
            from maa_common import RUNS_DIR, RUN_LOCK_PATH, atomic_write_json


            def finish(run_id, snapshot):
                atomic_write_json(RUNS_DIR / f"{run_id}.json", snapshot)
                with (RUNS_DIR / f"{run_id}.log").open("a") as handle:
                    handle.write("")
                fd = os.open(str(RUN_LOCK_PATH), os.O_RDWR | os.O_CREAT)
                os.close(fd)


            def scratch(root):
                atomic_write_json(root / "x.json", {})
            """,
            maa_copilot="""\
            from maa_common import RUNS_DIR, atomic_write_json


            def finish(run_id, snapshot):
                atomic_write_json(RUNS_DIR / f"{run_id}-report.json", snapshot)
            """,
        )
        sites = {"maa_daily.scratch": [structure.TEMP_LABEL]}
        files: dict = {}
        (project.root / "deploy.py").write_text(
            "import maa_common\n\n\ndef seed():\n    maa_common.atomic_write_json(maa_common.CONFIG_PATH, {})\n",
            encoding="utf-8",
        )
        (project.root / "daemon").mkdir()
        (project.root / "daemon" / "init_daemon.py").write_text(
            "from maa_common import PLAN_PATH\n\nPLAN_PATH.write_text('')\n", encoding="utf-8"
        )
        project = structure.Project(project.root, layers=self.LAYERS)
        self.assertEqual(structure.check_writers(project, _writers_baseline(files=files, sites=sites)), [])
        ops = {(site.module.key, site.target) for site in structure.ops_writes(project)}
        self.assertIn(("deploy", "state/maa/config.json"), ops)
        self.assertIn(("daemon/init_daemon", "state/maa/plan.json"), ops)

    def test_a_writer_that_went_away_makes_the_entry_stale(self) -> None:
        project = self.tree(
            maa_daily="""\
            from maa_common import PLAN_PATH, atomic_write_json


            def save(plan):
                atomic_write_json(PLAN_PATH, plan)
            """,
            maa_copilot="""\
            from maa_common import PLAN_PATH, atomic_write_json


            def save(plan):
                atomic_write_json(PLAN_PATH, plan)
            """,
        )
        baseline = _writers_baseline(files={"state/maa/plan.json": ["maa_action", "maa_copilot", "maa_daily"]})
        self.assertOneError(
            structure.check_writers(project, baseline),
            "白名单过期",
            "writers.files",
            '"state/maa/plan.json": ["maa_action", "maa_copilot", "maa_daily"]\n  改成\n'
            '    "state/maa/plan.json": ["maa_copilot", "maa_daily"]',
        )
        baseline = _writers_baseline(files={"state/maa/config.json": ["maa_common", "maa_daily"]})
        errors = structure.check_writers(project, baseline)
        self.assertIn(
            '删掉这一行：\n    "state/maa/config.json": ["maa_common", "maa_daily"]',
            "\n".join(errors),
        )
        self.assertIn("现在只剩 maa_common 写", "\n".join(errors))

    def test_a_declaration_without_an_unrecognised_write_is_stale(self) -> None:
        project = self.tree()
        self.assertOneError(
            structure.check_writers(project, _writers_baseline(sites={"maa_daily.gone": ["state/maa/x.json"]})),
            "白名单过期",
            "writers.write_sites",
            '删掉这一行：\n    "maa_daily.gone": ["state/maa/x.json"]',
        )


GUIDE = """\
# 指南

## 8. 不可破坏的不变量

### 8.1 一组
| # | 不变量 | 落点 | 来由 |
|---|---|---|---|
| 1 | 有测试 | `foo()` + `FooTests` | — |
| 2 | 只有文件 | `tests/test_sample.py` | — |
| 3 | 只有函数 | `foo()` / `test_bar_works()` | — |
| 4 | **切线后退役（编号不复用）**：没了 | `foo()` | — |
| 5 | **切线后退役（编号不复用）**：保留一部分 | `foo()` | — |
{extra}
## 9. 别的

| 9 | 不在 §8 里 | `foo()` | — |
"""

SAMPLE_TEST = """\
import unittest


class FooTests(unittest.TestCase):
    def test_bar_works(self):
        pass
"""


def _invariants_baseline(missing: List[str] | None = None) -> dict:
    return {"invariants": {"initial": 0, "missing_tests": missing or []}}


class InvariantAnalyzerTests(_TreeCase):
    def tree(self, extra: str = "") -> structure.Project:
        return self.make_tree(
            {"docs/DEV_GUIDE.md": GUIDE.replace("{extra}", extra), "tests/test_sample.py": SAMPLE_TEST},
            layers={},
        )

    def test_rows_retirement_and_test_names_are_parsed(self) -> None:
        project = self.tree()
        rows = {row.number: row for row in structure.invariants(project)}
        self.assertEqual(sorted(rows), ["1", "2", "3", "4", "5"])  # §9 的表不算
        self.assertTrue(rows["4"].retired)
        self.assertFalse(rows["5"].retired)  # 带「保留」不豁免
        self.assertEqual(rows["1"].test_names(), ["FooTests"])
        self.assertEqual(rows["3"].test_names(), ["test_bar_works"])
        self.assertEqual(rows["1"].line, 8)

    def test_an_invariant_without_a_real_test_is_red(self) -> None:
        project = self.tree()
        self.assertOneError(
            structure.check_invariants(project, _invariants_baseline()),
            "不变量 #5（docs/DEV_GUIDE.md:12）没写明一个真实存在的测试",
            "落点",
            "别往白名单里加",
        )
        self.assertEqual(structure.check_invariants(project, _invariants_baseline(["5"])), [])

    def test_a_renamed_test_in_the_landing_column_is_red(self) -> None:
        project = self.tree("| 6 | 名字写错了 | `test_bar_works` / `GoneTests` / `tests/test_gone.py` | — |\n")
        errors = structure.check_invariants(project, _invariants_baseline(["5"]))
        self.assertEqual(len(errors), 2, "\n\n".join(errors))
        self.assertIn("不变量 #6（docs/DEV_GUIDE.md:13）的落点写了 `GoneTests`，但 tests/ 里没有这个类", errors[0])
        self.assertIn("`tests/test_gone.py`，但 tests/ 里没有这个文件", errors[1])

    def test_a_duplicate_number_is_red(self) -> None:
        project = self.tree("| 3 | 又一个 3 | `FooTests` | — |\n")
        self.assertOneError(
            structure.check_invariants(project, _invariants_baseline(["5"])),
            "不变量编号重复：#3",
            "docs/DEV_GUIDE.md:10",
            "docs/DEV_GUIDE.md:13",
        )

    def test_an_entry_whose_test_was_written_down_is_stale(self) -> None:
        project = self.tree()
        self.assertOneError(
            structure.check_invariants(project, _invariants_baseline(["5", "2"])),
            "白名单过期",
            "invariants.missing_tests",
            '删掉这一行：\n    "2"',
        )


def _branchy(name: str, branches: int, indent: str = "") -> str:
    """圈复杂度正好是 1 + branches 的函数。"""
    body = "".join(f"{indent}    if x == {i}:\n{indent}        return {i}\n" for i in range(branches))
    return f"{indent}def {name}(x):\n{body}{indent}    return -1\n"


def _complexity_baseline(functions: dict | None = None, moved: dict | None = None) -> dict:
    return {"complexity": {"initial": 0, "functions": functions or {}, "moved": moved or {}}}


class ComplexityAnalyzerTests(_TreeCase):
    def metrics(self, source: str) -> Dict[str, structure.FunctionMetric]:
        project = self.make_tree({"scripts/low.py": source}, layers={"low": 0})
        return structure.function_metrics(project)

    def test_every_counted_construct_adds_one(self) -> None:
        source = """\
        def f(items, flag):
            if flag and items or not items:      # if +1，布尔运算 3 个操作数 +2
                pass
            elif flag:                           # +1
                pass
            for item in items:                   # +1
                while item:                      # +1
                    item -= 1
            try:
                pass
            except ValueError:                   # +1
                pass
            except OSError:                      # +1
                pass
            assert flag                          # +1
            value = 1 if flag else 2             # +1
            return [x for x in items if x if value for _ in x]  # for +1，两个 if +2，再一个 for +1
        """
        metric = self.metrics(source)["low.f"]
        self.assertEqual(metric.complexity, 1 + 3 + 1 + 1 + 1 + 2 + 1 + 1 + 4)
        self.assertEqual(metric.lines, 17)

    def test_nested_functions_and_methods_are_counted_on_their_own(self) -> None:
        source = """\
        class Box:
            def method(self, x):
                if x:
                    return 1

                def inner(y):
                    if y:
                        return 2
                    if not y:
                        return 3
                return inner
        """
        metrics = self.metrics(source)
        self.assertEqual(metrics["low.Box.method"].complexity, 2)
        self.assertEqual(metrics["low.Box.method.inner"].complexity, 3)

    def test_a_new_complex_function_is_red(self) -> None:
        project = self.make_tree({"scripts/low.py": _branchy("big", 15) + "\n\n" + _branchy("ok", 14)}, layers={"low": 0})
        self.assertOneError(
            structure.check_complexity(project, _complexity_baseline()),
            "函数太复杂：scripts/low.py:1 low.big 圈复杂度 16",
            "上限：圈复杂度 15、行数 100",
            "改法",
            "别往白名单里加",
        )

    def test_a_long_function_is_red(self) -> None:
        body = "def long():\n" + "    x = 1\n" * 100
        project = self.make_tree({"scripts/low.py": body}, layers={"low": 0})
        self.assertOneError(structure.check_complexity(project, _complexity_baseline()), "low.long 圈复杂度 1、行数 101")

    def test_a_whitelisted_function_may_not_grow(self) -> None:
        project = self.make_tree({"scripts/low.py": _branchy("big", 20)}, layers={"low": 0})
        lines = structure.function_metrics(project)["low.big"].lines
        baseline = _complexity_baseline({"low.big": {"complexity": 20, "lines": lines}})
        self.assertOneError(
            structure.check_complexity(project, baseline),
            "复杂度只降不升：scripts/low.py:1 low.big 登记的是圈复杂度 20",
            "现在是 21",
            "别把登记值改大",
        )
        baseline = _complexity_baseline({"low.big": {"complexity": 21, "lines": lines}})
        self.assertEqual(structure.check_complexity(project, baseline), [])

    def test_a_shrunk_function_must_lower_or_drop_its_entry(self) -> None:
        project = self.make_tree({"scripts/low.py": _branchy("big", 18) + "\n\n" + _branchy("small", 3)}, layers={"low": 0})
        big = structure.function_metrics(project)["low.big"]
        baseline = _complexity_baseline({
            "low.big": {"complexity": 25, "lines": big.lines + 5},
            "low.small": {"complexity": 20, "lines": 40},
        })
        errors = structure.check_complexity(project, baseline)
        self.assertEqual(len(errors), 2, "\n\n".join(errors))
        self.assertIn(
            f'改成\n    "low.big": {{"complexity": 19, "lines": {big.lines}}}',
            errors[0],
        )
        self.assertIn('删掉这一行：\n    "low.small": {"complexity": 20, "lines": 40}', errors[1])
        self.assertIn("已经降到阈值以内", errors[1])

    def test_a_renamed_function_points_at_the_moved_table(self) -> None:
        project = self.make_tree({"scripts/low.py": _branchy("renamed", 20)}, layers={"low": 0})
        lines = structure.function_metrics(project)["low.renamed"].lines
        baseline = _complexity_baseline({"low.original": {"complexity": 21, "lines": lines}})
        errors = structure.check_complexity(project, baseline)
        self.assertEqual(len(errors), 2, "\n\n".join(errors))
        self.assertIn("如果它是白名单里 low.original 改名或搬过来的", errors[0])
        self.assertIn('complexity.moved 里写 "旧名": "low.renamed"', errors[0])
        self.assertIn("low.original 已经没有了", errors[1])
        baseline = _complexity_baseline({"low.renamed": {"complexity": 21, "lines": lines}}, {"low.original": "low.renamed"})
        self.assertEqual(structure.check_complexity(project, baseline), [])
        baseline = _complexity_baseline({}, {"low.original": "low.renamed"})
        self.assertIn("complexity.moved", "\n".join(structure.check_complexity(project, baseline)))


MAIN_BASELINE = {
    "imports": {"initial": 3, "upward": ["a -> b"], "cycles": [["a", "b", "c"]]},
    "writers": {"initial": 1, "files": {"state/maa/plan.json": ["x", "y", "z"]}, "write_sites": {"x.f": ["state/maa/a.json"]}},
    "invariants": {"initial": 2, "missing_tests": ["1", "5b"]},
    "complexity": {"initial": 1, "functions": {"m.f": {"complexity": 30, "lines": 120}}, "moved": {}},
}


class BaselineGrowthTests(unittest.TestCase):
    def test_a_shrunk_baseline_passes(self) -> None:
        shrunk = {
            "imports": {"upward": [], "cycles": [["a", "b"]]},
            "writers": {"files": {"state/maa/plan.json": ["x", "y"]}, "write_sites": {"x.f": ["a"], "new.g": ["b"]}},
            "invariants": {"missing_tests": ["5b"]},
            "complexity": {"functions": {"m.f": {"complexity": 29, "lines": 120}}, "moved": {}},
        }
        self.assertEqual(structure.baseline_growth(MAIN_BASELINE, MAIN_BASELINE), [])
        self.assertEqual(structure.baseline_growth(shrunk, MAIN_BASELINE), [])

    def test_every_kind_of_growth_is_red(self) -> None:
        grown = {
            "imports": {"upward": ["a -> b", "c -> d"], "cycles": [["a", "b", "c", "d"]]},
            "writers": {"files": {"state/maa/plan.json": ["w", "x"], "state/maa/config.json": ["p", "q"]}},
            "invariants": {"missing_tests": ["1", "7"]},
            "complexity": {"functions": {"m.f": {"complexity": 30, "lines": 121}, "m.g": {"complexity": 16, "lines": 10}}},
        }
        errors = structure.baseline_growth(grown, MAIN_BASELINE)
        text = "\n\n".join(errors)
        self.assertEqual(len(errors), 7, text)
        for needle in (
            '"c -> d"',
            '["a", "b", "c", "d"]',
            "state/maa/plan.json 多了写入方 w",
            "state/maa/config.json 在 main 上不是多写入方",
            "不变量 #7 在 main 上不缺测试",
            "m.f 的登记值比 main 大：lines 120 → 121",
            "m.g 在 main 上不在白名单里",
        ):
            self.assertIn(needle, text)
        self.assertIn("白名单只减不增", errors[0])

    def test_a_moved_function_is_compared_against_its_old_entry(self) -> None:
        moved = {"complexity": {"functions": {"n.f": {"complexity": 30, "lines": 100}}, "moved": {"m.f": "n.f"}}}
        self.assertEqual(structure.baseline_growth(moved, MAIN_BASELINE), [])
        moved["complexity"]["functions"]["n.f"]["complexity"] = 31
        self.assertIn("n.f（从 main 的 m.f 搬来）的登记值比 main 大", "\n".join(structure.baseline_growth(moved, MAIN_BASELINE)))

    def test_no_main_means_no_baseline(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        main, reason = structure.load_main_baseline(Path(tmp.name))
        self.assertIsNone(main)
        self.assertIn("git", reason)


if __name__ == "__main__":
    unittest.main()
