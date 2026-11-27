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


if __name__ == "__main__":
    unittest.main()
