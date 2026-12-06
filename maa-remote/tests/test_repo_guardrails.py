"""将文档中的可机械执行规则落成自动化单测守门。

涵盖：
- §8 原缺测试不变量的显式验证（#5 截图先于关游戏、#6 长任务经 Popen 异步派发、
  #10 开跑后冻结快照、#11 maa 子进程显式传 env、#16 森空岛 token 不进 argv、
  #17 copilot 精确查 stage_index）
- 代码卫生：生产代码禁止裸 except / BaseException、BLE001 必须写明原因、单测先 import _isolation
- 跨端边界：Mac App 不链接 MaaCore / 不拿排他 run.lock / 不直调 maa run/update；iOS 不碰本机后端文件
- 活跃文档相对链接不坏；commit message 规则校验
"""

from __future__ import annotations

import ast
import io
import re
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
REPO = ROOT.parent
sys.path.insert(0, str(ROOT / "tests"))
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "tools"))

import _isolation  # noqa: E402
import check_commit_msg  # noqa: E402
import maa_action  # noqa: E402
import maa_common  # noqa: E402
import maa_daily  # noqa: E402
import maa_skland  # noqa: E402


def tearDownModule() -> None:
    _isolation.assert_shared_home_clean()


def _prod_python_files() -> list[Path]:
    return [
        *sorted((ROOT / "scripts").glob("*.py")),
        *sorted((ROOT / "daemon").glob("*.py")),
        ROOT / "deploy.py",
    ]


class InvariantEnforcementTests(unittest.TestCase):
    """补齐 DEV_GUIDE §8 里原先记在 missing_tests 里的机械守门。"""

    def test_daily_screenshot_runs_before_close_game(self) -> None:
        """不变量 #5：CloseDown 不进任务链；截图在 maa run 之后、关游戏之前。"""
        source = (ROOT / "scripts" / "maa_daily.py").read_text(encoding="utf-8")
        tree = ast.parse(source, filename="scripts/maa_daily.py")
        execute_fn = next(
            node
            for node in tree.body
            if isinstance(node, ast.FunctionDef) and node.name == "_execute"
        )
        run_lines: list[int] = []
        shot_lines: list[int] = []
        close_lines: list[int] = []
        for node in ast.walk(execute_fn):
            if not isinstance(node, ast.Call):
                continue
            fn = node.func
            name = fn.attr if isinstance(fn, ast.Attribute) else fn.id if isinstance(fn, ast.Name) else ""
            if name == "run_maa_resilient":
                run_lines.append(node.lineno)
            elif name == "capture_home_screenshot":
                shot_lines.append(node.lineno)
            elif name == "close_game":
                close_lines.append(node.lineno)
        self.assertTrue(run_lines and shot_lines and close_lines)
        self.assertLess(min(run_lines), min(shot_lines), "截图必须在 maa run 之后")
        self.assertLess(max(shot_lines), min(close_lines), "截图必须在关游戏之前")

    def test_action_long_runs_spawn_via_popen(self) -> None:
        """不变量 #6：耗时的开跑/抄作业/更新派发经 Popen 后台启动，不阻塞调用方。"""
        source = (ROOT / "scripts" / "maa_action.py").read_text(encoding="utf-8")
        tree = ast.parse(source, filename="scripts/maa_action.py")
        funcs = {node.name: node for node in tree.body if isinstance(node, ast.FunctionDef)}
        for name in ("run_local", "run_start", "dispatch_batch", "start_copilot_search", "upstream_update"):
            self.assertIn(name, funcs, f"maa_action.py 缺少 {name}")
            calls = {
                node.func.attr
                for node in ast.walk(funcs[name])
                if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
            }
            self.assertIn("Popen", calls, f"maa_action.{name} 必须用 Popen 异步派发")

    def test_plan_snapshot_is_frozen_after_start(self) -> None:
        """不变量 #10：开跑拿到 effective_plan 快照后，改 plan.json 不影响本场渲染。"""
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            plan_path = state_dir / "plan.json"
            defaults_path = state_dir / "defaults.json"
            config_path = state_dir / "config.json"
            with (
                mock.patch.object(maa_common, "PLAN_PATH", plan_path),
                mock.patch.object(maa_common, "DEFAULTS_PATH", defaults_path),
                mock.patch.object(maa_common, "CONFIG_PATH", config_path),
            ):
                now = datetime(2026, 12, 6, 8, 0, tzinfo=maa_common.BEIJING)
                maa_common.atomic_write_json(
                    plan_path,
                    {
                        "schema_version": maa_common.PLAN_SCHEMA_VERSION,
                        "date": "2026-12-06",
                        "sessions": {"am": {"stage": "CE-6"}},
                    },
                )
                config = maa_common.load_config()
                frozen = maa_common.effective_plan(now, "am")
                self.assertEqual(frozen["stage"], "CE-6")

                # 开跑之后外部改了 plan.json
                maa_common.atomic_write_json(
                    plan_path,
                    {
                        "schema_version": maa_common.PLAN_SCHEMA_VERSION,
                        "date": "2026-12-06",
                        "sessions": {"am": {"stage": "1-7", "skip": True}},
                    },
                )
                rendered = maa_daily.render_daily_toml(frozen, config)
                self.assertIn('stage = "CE-6"', rendered)
                self.assertNotIn('stage = "1-7"', rendered)

    def test_every_maa_subprocess_passes_explicit_env(self) -> None:
        """不变量 #11：全库所有调 maa-cli 的子进程必须显式传 env（经 maa_subprocess_env 注入 MAA_CONFIG_DIR）。"""
        offenders: list[str] = []
        for path in sorted((ROOT / "scripts").glob("*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call):
                    continue
                fn = node.func
                name = fn.attr if isinstance(fn, ast.Attribute) else fn.id if isinstance(fn, ast.Name) else ""
                if name not in {"run", "Popen", "check_output", "check_call"}:
                    continue
                if not node.args:
                    continue
                cmd_src = ast.unparse(node.args[0]).lower()
                if "maa_bin" in cmd_src or "'maa'" in cmd_src or '"maa"' in cmd_src or "[maa," in cmd_src:
                    has_env = any(kw.arg == "env" for kw in node.keywords)
                    if not has_env:
                        offenders.append(f"{path.name}:{node.lineno} {ast.unparse(node)[:120]}")
        self.assertEqual(offenders, [], "调 maa-cli 未显式传 env：\n" + "\n".join(offenders))

        env = maa_common.maa_subprocess_env(maa_common.load_config())
        self.assertEqual(env.get("MAA_CONFIG_DIR"), str(maa_common.MAA_CONFIG_DIR))

    def test_skland_cli_never_accepts_token_in_argv(self) -> None:
        """不变量 #16：森空岛 token 只能走 stdin，CLI argv 不接受 token 参数。"""
        stderr = io.StringIO()
        with mock.patch.object(sys, "stderr", stderr):
            rc = maa_skland.main(["--token", "secret-should-never-work"])
        self.assertEqual(rc, 2)
        with mock.patch.object(maa_skland, "link_from_stdin", return_value=0) as link_mock:
            rc = maa_skland.main(["link"])
        self.assertEqual(rc, 0)
        link_mock.assert_called_once_with()

    def test_valid_copilot_stage_uses_exact_stage_index_lookup(self) -> None:
        """不变量 #17：抄作业关卡只认本地 stage_index 精确查表，不猜别名或模糊匹配。"""
        fake_index = {
            "codes": {"DS-8": "act46side_08", "1-7": "main_01-07"},
            "stages": {"act46side_08": "DS-8", "main_01-07": "1-7"},
        }
        config = maa_common.load_config()
        with mock.patch.object(maa_action.maa_copilot, "load_stage_index", return_value=fake_index):
            self.assertEqual(maa_action.valid_copilot_stage("DS-8", config), ("act46side_08", "DS-8"))
            self.assertEqual(maa_action.valid_copilot_stage("act46side_08", config), ("act46side_08", "DS-8"))
            self.assertIsNone(maa_action.valid_copilot_stage("DS-88", config))
            self.assertIsNone(maa_action.valid_copilot_stage("星星8", config))
            self.assertIsNone(maa_action.valid_copilot_stage("DS", config))


class CodeHygieneGuardrailTests(unittest.TestCase):
    """取代 DEV_GUIDE §9 中原本只靠文档约定的静态规范。"""

    def test_no_bare_or_base_exception_in_prod(self) -> None:
        hits: list[str] = []
        for path in _prod_python_files():
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for node in ast.walk(tree):
                if not isinstance(node, ast.ExceptHandler):
                    continue
                if node.type is None:
                    hits.append(f"{path.relative_to(ROOT)}:{node.lineno} 裸 except:")
                    continue
                tname = ast.unparse(node.type)
                if "BaseException" in tname:
                    hits.append(f"{path.relative_to(ROOT)}:{node.lineno} except {tname}")
        self.assertEqual(hits, [], "生产代码不允许裸 except 或 except BaseException：\n" + "\n".join(hits))

    def test_ble001_noqa_includes_reason(self) -> None:
        hits: list[str] = []
        for path in _prod_python_files():
            for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                if "BLE001" in line and not re.search(r"BLE001\s*—\s*\S", line):
                    hits.append(f"{path.relative_to(ROOT)}:{lineno} {line.strip()}")
        self.assertEqual(hits, [], "每个 `# noqa: BLE001` 必须用 `— <原因>` 说明理由：\n" + "\n".join(hits))

    def test_all_tests_import_isolation_before_scripts(self) -> None:
        script_mods = {path.stem for path in (ROOT / "scripts").glob("*.py")}
        hits: list[str] = []
        for path in sorted((ROOT / "tests").glob("test_*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            seen_iso = False
            for node in tree.body:
                names: list[str] = []
                if isinstance(node, ast.Import):
                    names = [alias.name.split(".")[0] for alias in node.names]
                elif isinstance(node, ast.ImportFrom) and node.module:
                    names = [node.module.split(".")[0]]
                for name in names:
                    if name == "_isolation":
                        seen_iso = True
                    elif name in script_mods and not seen_iso:
                        hits.append(f"{path.name}:{node.lineno} 在 import _isolation 之前 import 了 {name}")
            if not seen_iso:
                hits.append(f"{path.name} 未 import _isolation")
        self.assertEqual(hits, [], "单测必须先 import _isolation 再 import scripts/ 模块：\n" + "\n".join(hits))


class AppBoundaryGuardrailTests(unittest.TestCase):
    """取代 AGENTS.md 中的跨端边界散文约束。"""

    @unittest.skipUnless((REPO / "gui").is_dir(), "没有 gui/ 目录")
    def test_mac_gui_does_not_link_maacore_or_acquire_exclusive_run_lock(self) -> None:
        pbx = (REPO / "gui" / "MeoAsstMac.xcodeproj" / "project.pbxproj").read_text(encoding="utf-8")
        self.assertNotIn("MaaCore", pbx, "Mac App 是纯前端，不得链接 MaaCore")

        hits: list[str] = []
        for path in sorted((REPO / "gui" / "MeoAsstMac" / "Remote").rglob("*.swift")):
            text = path.read_text(encoding="utf-8")
            rel = path.relative_to(REPO).as_posix()
            for forbidden in ("LOCK_EX", "libMaaCore", '"maa", "run"', '"maa", "update"'):
                if forbidden in text:
                    hits.append(f"{rel} 出现 {forbidden}")
        self.assertEqual(hits, [], "Mac App 不得持排他 run.lock 或直调 maa：\n" + "\n".join(hits))

    @unittest.skipUnless((REPO / "ios").is_dir(), "没有 ios/ 目录")
    def test_ios_app_never_touches_local_backend_files(self) -> None:
        hits: list[str] = []
        for path in sorted((REPO / "ios" / "WadosMAAiOS").rglob("*.swift")):
            text = path.read_text(encoding="utf-8")
            rel = path.relative_to(REPO).as_posix()
            for forbidden in (".wados-maa", "WADOS_MAA_HOME", "maa_action.py", "run.lock", "Process("):
                if forbidden in text:
                    hits.append(f"{rel} 出现 {forbidden}")
        self.assertEqual(hits, [], "iOS App 只走 HTTPS API，不得碰本机后端文件：\n" + "\n".join(hits))


class DocsLinkAndCommitLintTests(unittest.TestCase):
    """活跃文档的本地相对链接守门 + commit message 规则校验。"""

    LINK_RE = re.compile(r"\[[^\]]+\]\(([^)]+)\)")

    def test_active_docs_have_no_broken_local_links(self) -> None:
        candidates = [
            REPO / "README.md",
            REPO / "AGENTS.md",
            REPO / "HANDOFF.md",
            REPO / "gui" / "README.md",
            REPO / "maa-remote" / "README.md",
            REPO / "maa-remote" / "docs" / "DEV_GUIDE.md",
            REPO / "docs" / "IOS_RESIGN_SHORTCUT.md",
        ]
        broken: list[str] = []
        for doc in candidates:
            if not doc.is_file():
                continue
            in_fence = False
            for lineno, line in enumerate(doc.read_text(encoding="utf-8").splitlines(), 1):
                if line.lstrip().startswith("```"):
                    in_fence = not in_fence
                    continue
                if in_fence:
                    continue
                for match in self.LINK_RE.finditer(line):
                    raw = match.group(1).strip().split()[0]
                    if raw.startswith(("http://", "https://", "mailto:", "#")):
                        continue
                    target = raw.split("#", 1)[0]
                    if not target:
                        continue
                    resolved = (doc.parent / target).resolve()
                    if not resolved.exists():
                        broken.append(f"{doc.relative_to(REPO)}:{lineno} -> {raw}")
        self.assertEqual(broken, [], "活跃文档里有断链：\n" + "\n".join(broken))

    def test_commit_message_validator(self) -> None:
        self.assertEqual(check_commit_msg.validate_commit_message("fix: 修复活动推送文案\n"), [])
        self.assertEqual(check_commit_msg.validate_commit_message("docs: 更新指南\n\n两行说明\n"), [])
        self.assertEqual(check_commit_msg.validate_commit_message("Merge branch 'dev' into main\n"), [])
        self.assertTrue(check_commit_msg.validate_commit_message("bad: 不在白名单里\n"))
        self.assertTrue(check_commit_msg.validate_commit_message("fix:冒号后没空格\n"))
        self.assertTrue(check_commit_msg.validate_commit_message("fix: 末尾带句号。\n"))
        self.assertTrue(
            check_commit_msg.validate_commit_message("fix: 正常标题\n\nCo-Authored-By: Bot <b@x>\n")
        )
        self.assertTrue(
            check_commit_msg.validate_commit_message("fix: 正常标题\n\nClaude-Session: abc\n")
        )
        self.assertTrue(
            check_commit_msg.validate_commit_message("fix: 正常标题\n\nGenerated with Claude Code\n")
        )


if __name__ == "__main__":
    unittest.main()
