"""部署（`deploy.py`）：独立模式部署、`--check`、版本漂移与退役配置键。"""
from __future__ import annotations

import contextlib
import io
import json
import os
import plistlib
import shutil
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "tests"))

# 必须先于任何 scripts/ 模块：把 HOME 换成临时目录，碰真实 home / 外网当场炸。
import _isolation  # noqa: E402
import _helpers  # noqa: E402
import maa_playcover  # noqa: E402
import maa_upstream  # noqa: E402
import deploy  # noqa: E402


# 设备层桩见 `_isolation.NoRealGame`：开游戏、TERM、点屏幕、pgrep 一律当场炸。
_DEVICE_GUARDS: list = []
# 网络 / 游戏数据模块级桩，见 `_helpers.start_module_patches()`。
_MODULE_PATCHES: list = []


def setUpModule() -> None:
    _DEVICE_GUARDS[:] = _isolation.guard_devices()
    _MODULE_PATCHES[:] = _helpers.start_module_patches()


def tearDownModule() -> None:
    _helpers.stop_patches(_MODULE_PATCHES)
    for item in reversed(_DEVICE_GUARDS):
        item.stop()
    _isolation.assert_shared_home_clean()


class StandaloneDeployTests(unittest.TestCase):
    """`deploy.py --standalone` 部署与 `--check` 只读体检（零触碰 Hermes）。"""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="wados-deploy-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.user_home = self.root / "home"
        self.target_home = self.user_home / ".wados-maa"
        self.hermes_home = self.user_home / ".hermes"
        self.maa_cfg = self.user_home / ".config" / "maa-cli"

        self.verified = deploy.load_verified_versions()
        apps = self.root / "Applications"
        self.playcover_app = apps / "PlayCover.app"
        self.betterdisplay_app = apps / "BetterDisplay.app"
        self.arknights_app = self.user_home / deploy.ARKNIGHTS_APP_RELATIVE_PATH
        self.write_app_version(self.playcover_app / "Contents", self.verified["PlayCover"])
        self.write_app_version(self.betterdisplay_app / "Contents", self.verified["BetterDisplay"])
        self.write_app_version(self.arknights_app, self.verified["Arknights"])

        self.real_probe_maa_versions = deploy.probe_maa_versions

        def fake_swift(name: str, _consequence: str) -> None:
            path = deploy.HERMES_HOME / "scripts" / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"\xcf\xfa\xed\xfe compiled")

        def fake_launcher(home: Path | None = None) -> None:
            path = (home or deploy.HERMES_HOME) / "scripts" / deploy.LAUNCHER_NAME
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"\xcf\xfa\xed\xfe launcher")

        maa_probe = patch.object(
            deploy,
            "probe_maa_versions",
            return_value=(self.verified["maa-cli"], self.verified["MaaCore"]),
        )
        self.maa_probe_mock = maa_probe.start()
        self.addCleanup(maa_probe.stop)
        for item in (
            patch.object(deploy, "USER_HOME", self.user_home),
            patch.object(deploy, "HERMES_HOME", self.target_home),
            patch.object(deploy, "MAA_CONFIG_HOME", self.maa_cfg),
            patch.object(deploy, "PLAYCOVER_APP", self.playcover_app),
            patch.object(deploy, "BETTERDISPLAY_APP", self.betterdisplay_app),
            patch.object(deploy, "changed", []),
            patch.object(deploy, "_compile_swift", side_effect=fake_swift),
            patch.object(deploy, "deploy_launcher", side_effect=fake_launcher),
        ):
            item.start()
            self.addCleanup(item.stop)

    @staticmethod
    def write_app_version(directory: Path, version: str | None) -> None:
        directory.mkdir(parents=True, exist_ok=True)
        document: dict = {"CFBundleIdentifier": "example.app"}
        if version is not None:
            document["CFBundleShortVersionString"] = version
        with (directory / "Info.plist").open("wb") as handle:
            plistlib.dump(document, handle)

    def snapshot(self) -> dict[str, tuple]:
        state: dict[str, tuple] = {}
        for directory, dirs, files in os.walk(self.user_home):
            for name in [*dirs, *files]:
                path = Path(directory) / name
                info = path.lstat()
                content = path.read_bytes() if path.is_file() and not path.is_symlink() else None
                state[str(path)] = (info.st_mode, info.st_mtime_ns, info.st_size, content)
        return state

    def deploy_clean(self) -> dict:
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = deploy.main(["--standalone", "--target-home", str(self.target_home)])
        self.assertEqual(code, 0, out.getvalue())
        deploy.changed.clear()
        return json.loads(out.getvalue())

    def run_check(self) -> tuple[int, str]:
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = deploy.main(["--standalone", "--target-home", str(self.target_home), "--check"])
        return code, out.getvalue()

    def test_script_names_match_the_repository_scripts(self) -> None:
        self.assertEqual(len(deploy.SCRIPT_NAMES), len(set(deploy.SCRIPT_NAMES)))
        self.assertEqual(
            set(deploy.SCRIPT_NAMES),
            {path.name for path in (deploy.ROOT / "scripts").glob("*.py")},
        )

    def test_deploy_scripts_copies_exactly_the_script_names(self) -> None:
        deploy.deploy_scripts()
        self.assertEqual(
            sorted(path.name for path in (self.target_home / "scripts").iterdir()),
            sorted(deploy.SCRIPT_NAMES),
        )

    def test_standalone_deploy_and_check_without_touching_hermes(self) -> None:
        result = self.deploy_clean()
        self.assertTrue(result["ok"])
        self.assertEqual(result["mode"], "standalone")

        # 零触碰 Hermes 文件（adapter / config.yaml / .env / skills 均不存在）
        self.assertFalse(self.hermes_home.exists())
        self.assertFalse((self.target_home / "skills").exists())
        self.assertFalse((self.target_home / ".env").exists())
        self.assertFalse((self.target_home / "config.yaml").exists())

        daemon_cfg = json.loads((self.target_home / "daemon" / "daemon.json").read_text(encoding="utf-8"))
        self.assertFalse(daemon_cfg["depot_enabled"])
        self.assertTrue((self.target_home / "daemon" / "io.github.ffkiyo7.wados-maa.daemon.plist").is_file())

        before = self.snapshot()
        check_code, check_out = self.run_check()
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(deploy.changed, [])
        self.assertEqual(check_code, 0, check_out)
        self.assertEqual(check_out.count("\n"), 1, "输出必须是一行 JSON")

        report = json.loads(check_out)
        self.assertTrue(report["ok"], report)
        self.assertEqual(report["mode"], "standalone")
        self.assertEqual(report["missing"], [])
        self.assertEqual(report["mismatched"], [])
        self.assertEqual(list(report["versions"]), list(deploy.CHECKED_COMPONENTS))
        self.assertEqual(
            report["versions"],
            {
                name: {"installed": self.verified[name], "verified": self.verified[name], "match": True}
                for name in deploy.CHECKED_COMPONENTS
            },
        )
        self.assertEqual(report["warnings"], [])

    def test_script_drift_is_mismatched_and_helpers_are_only_existence_checked(self) -> None:
        self.deploy_clean()
        script = self.target_home / "scripts" / "maa_daily.py"
        script.write_bytes(script.read_bytes() + b"# drift\n")
        before = self.snapshot()
        code, output = self.run_check()
        self.assertEqual(self.snapshot(), before)
        report = json.loads(output)
        self.assertEqual(code, 1)
        self.assertFalse(report["ok"])
        self.assertEqual(report["mismatched"], [str(script)])
        self.assertEqual(report["missing"], [])

        (self.target_home / "scripts" / "winmove").unlink()
        report = deploy.check_standalone(self.target_home)
        self.assertEqual(report["missing"], [str(self.target_home / "scripts" / "winmove")])
        self.assertEqual(report["mismatched"], [str(script)])

    def test_the_verified_versions_record_is_well_formed(self) -> None:
        document = json.loads(deploy.VERIFIED_VERSIONS_PATH.read_text(encoding="utf-8"))
        self.assertEqual(document["schema_version"], 1)
        components = document["components"]
        self.assertEqual(
            set(components),
            {"maa-cli", "MaaCore", "PlayCover", "MaaTools", "BetterDisplay", "Arknights"},
        )
        for name, entry in components.items():
            with self.subTest(component=name):
                self.assertIsInstance(entry["version"], str)
                self.assertTrue(entry["version"])
                datetime.strptime(entry["verified_at"], "%Y-%m-%d")
        self.assertEqual(components["PlayCover"]["branch"], "maa")
        self.assertTrue(components["PlayCover"]["version"].endswith(".maa"))
        # VERN 要游戏在跑才读得到：只记录，不进 --check。
        self.assertIs(components["MaaTools"]["checked_by_deploy"], False)
        self.assertNotIn("MaaTools", deploy.CHECKED_COMPONENTS)
        self.assertEqual(set(deploy.CHECKED_COMPONENTS), set(components) - {"MaaTools"})
        self.assertGreaterEqual(
            int(components["MaaTools"]["version"]), maa_playcover.MIN_MAATOOLS_VERSION
        )

    def test_version_drift_only_warns_and_the_check_writes_nothing(self) -> None:
        self.deploy_clean()
        self.write_app_version(self.playcover_app / "Contents", "4.1.0.maa")
        self.write_app_version(self.arknights_app, "2.8.01")
        self.maa_probe_mock.return_value = ("v0.8.0", self.verified["MaaCore"])
        before = self.snapshot()
        code, output = self.run_check()
        self.assertEqual(self.snapshot(), before)
        report = json.loads(output)
        self.assertEqual(code, 0)
        self.assertTrue(report["ok"])
        versions = report["versions"]
        self.assertEqual(
            versions["PlayCover"],
            {"installed": "4.1.0.maa", "verified": self.verified["PlayCover"], "match": False},
        )
        self.assertEqual(versions["maa-cli"]["installed"], "v0.8.0")
        self.assertFalse(versions["maa-cli"]["match"])
        self.assertTrue(versions["MaaCore"]["match"])
        self.assertFalse(versions["Arknights"]["match"])
        self.assertTrue(versions["BetterDisplay"]["match"])
        self.assertEqual(len(report["warnings"]), 1, report["warnings"])
        warning = report["warnings"][0]
        self.assertIn(f"maa-cli {self.verified['maa-cli']} → v0.8.0", warning)
        self.assertIn(f"PlayCover {self.verified['PlayCover']} → 4.1.0.maa", warning)
        self.assertIn("Arknights", warning)
        self.assertNotIn("MaaCore", warning)
        self.assertNotIn("BetterDisplay", warning)

    def test_unavailable_versions_are_null_and_warned_without_raising(self) -> None:
        self.deploy_clean()
        shutil.rmtree(self.betterdisplay_app)
        self.write_app_version(self.arknights_app, None)
        self.maa_probe_mock.return_value = ("v0.7.5", "")
        report = deploy.check_standalone(self.target_home)
        self.assertTrue(report["ok"])
        versions = report["versions"]
        for name in ("MaaCore", "BetterDisplay", "Arknights"):
            with self.subTest(component=name):
                self.assertEqual(
                    versions[name],
                    {"installed": None, "verified": self.verified[name], "match": None},
                )
        self.assertTrue(versions["maa-cli"]["match"])
        self.assertTrue(versions["PlayCover"]["match"])
        warnings = report["warnings"]
        self.assertIn("MaaCore 版本取不到：maa version 没有输出这一项", warnings)
        self.assertIn(f"BetterDisplay 版本取不到：{self.betterdisplay_app} 下没有 Info.plist", warnings)
        self.assertIn(
            f"Arknights 版本取不到：{self.arknights_app / 'Info.plist'} 里没有 CFBundleShortVersionString",
            warnings,
        )
        self.assertEqual(len(warnings), 3, warnings)

        # maa 本身起不来（探测抛任何异常）也只是两项取不到。
        self.maa_probe_mock.side_effect = OSError("No such file or directory: maa")
        self.maa_probe_mock.return_value = None
        versions = deploy.check_standalone(self.target_home)["versions"]
        self.assertIsNone(versions["maa-cli"]["installed"])
        self.assertIsNone(versions["MaaCore"]["installed"])

    def test_a_missing_record_warns_and_reports_installed_versions_only(self) -> None:
        self.deploy_clean()
        with patch.object(deploy, "VERIFIED_VERSIONS_PATH", self.user_home / "nope.json"):
            report = deploy.check_standalone(self.target_home)
        self.assertTrue(report["ok"])
        self.assertEqual(
            report["versions"]["PlayCover"],
            {"installed": self.verified["PlayCover"], "verified": None, "match": None},
        )
        self.assertEqual(len(report["warnings"]), 1, report["warnings"])
        self.assertTrue(report["warnings"][0].startswith("真机验证版本记录不可用："))

        bad = self.user_home / "bad.json"
        bad.write_text(json.dumps({"schema_version": 2, "components": {}}), encoding="utf-8")
        with self.assertRaisesRegex(RuntimeError, "schema_version 不是 1"):
            deploy.load_verified_versions(bad)

    def test_maa_versions_are_probed_through_the_plan_card_parser(self) -> None:
        config_path = self.target_home / "state" / "maa" / "config.json"
        config_path.parent.mkdir(parents=True)
        config_path.write_text(json.dumps({"maa_bin": "/fake/maa"}), encoding="utf-8")
        calls: list[list[str]] = []

        def fake_run(argv, *, env, timeout):
            calls.append(argv)
            return 0, "maa-cli v0.7.6\nMaaCore v6.22.0", ""

        with patch.object(maa_upstream, "_run_captured", side_effect=fake_run):
            self.assertEqual(self.real_probe_maa_versions(self.target_home), ("v0.7.6", "v6.22.0"))
        self.assertEqual(calls, [["/fake/maa", "version"]])

    def test_retired_clearing_keys_are_swept_from_the_live_config(self) -> None:
        self.assertIn("clearing_enabled", deploy.RETIRED_CONFIG_KEYS)
        for key in ("adb_path", "adb_address", "emulator_app", "game_package"):
            self.assertIn(key, deploy.RETIRED_CONFIG_KEYS)
        self.assertEqual(len(set(deploy.RETIRED_CONFIG_KEYS)), len(deploy.RETIRED_CONFIG_KEYS))
        repo = json.loads((ROOT / "state" / "config.json").read_text("utf-8"))
        for key in deploy.RETIRED_CONFIG_KEYS:
            self.assertNotIn(key, repo)
        for key in ("auto_copilot_min_lead_minutes", "copilot_raid_switch_task",
                    "annihilation_sanity"):
            self.assertIn(key, repo)

    def test_wados_maa_home_without_hermes_home_auto_enables_standalone(self) -> None:
        with patch.dict(os.environ, {"WADOS_MAA_HOME": "/tmp/x", "HERMES_HOME": ""}, clear=False):
            self.assertTrue(deploy.is_standalone_mode(False))
        with patch.dict(os.environ, {"WADOS_MAA_HOME": "/tmp/x", "HERMES_HOME": "/tmp/y"}, clear=False):
            self.assertFalse(deploy.is_standalone_mode(False))
            self.assertTrue(deploy.is_standalone_mode(True))


class DeployRefusesHermesModeTests(unittest.TestCase):
    """G12：不带 --standalone 的旧 Hermes 模式入口直接报错，什么都不写。"""

    def run_main(self, argv: list[str], env: dict[str, str]) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        standalone = patch.object(deploy, "deploy_standalone", side_effect=AssertionError("不该部署"))
        with patch.dict(os.environ, env, clear=False), standalone, \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = deploy.main(argv)
        return code, out.getvalue(), err.getvalue()

    def test_deploy_without_standalone_refuses(self) -> None:
        for env in ({"HERMES_HOME": "/tmp/h", "WADOS_MAA_HOME": ""}, {"HERMES_HOME": "", "WADOS_MAA_HOME": ""},
                    {"HERMES_HOME": "/tmp/h", "WADOS_MAA_HOME": "/tmp/w"}):
            for argv in ([], ["--check"]):
                with self.subTest(env=env, argv=argv):
                    code, out, err = self.run_main(argv, env)
                    self.assertEqual(code, 2)
                    self.assertEqual(out, "")
                    self.assertIn("--standalone", err)
                    self.assertIn("~/.hermes", err)

    def test_standalone_target_home_cannot_be_the_legacy_hermes_home(self) -> None:
        for raw in ("~/.hermes", "~/.hermes/", str(Path.home() / ".hermes")):
            with self.subTest(raw=raw):
                code, out, err = self.run_main(["--standalone", "--target-home", raw], {})
                self.assertEqual(code, 2)
                self.assertEqual(out, "")
                self.assertIn("~/.wados-maa", err)


class DeployDefaultsStageTests(unittest.TestCase):
    """G9：部署不再把用户设的默认关重置成 1-7；吃药 / 碎石照旧强制。"""

    def _deploy_with_live_defaults(self, live_defaults: object) -> dict:
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            hermes = root / "home"
            live = hermes / "state" / "maa"
            live.mkdir(parents=True)
            repo_state = root / "repo" / "state"
            repo_state.mkdir(parents=True)
            for name in ("plan.json", "last_run.json"):
                (repo_state / name).write_text("{}", encoding="utf-8")
            (repo_state / "defaults.json").write_text(json.dumps({"stage": "1-7"}), encoding="utf-8")
            (repo_state / "config.json").write_text(json.dumps({"schema_version": 1}), encoding="utf-8")
            (live / "defaults.json").write_text(json.dumps(live_defaults), encoding="utf-8")
            with patch.object(deploy, "ROOT", root / "repo"), patch.object(deploy, "HERMES_HOME", hermes):
                deploy.deploy_state("")
            return json.loads((live / "defaults.json").read_text(encoding="utf-8"))

    def test_a_stage_the_user_picked_survives_deploy(self) -> None:
        result = self._deploy_with_live_defaults(
            {"stage": "CE-6", "medicine": "all", "stone": 3, "source": "ios", "updated_at": "x"}
        )
        self.assertEqual(result["stage"], "CE-6")
        self.assertEqual(result["medicine"], "expiring")
        self.assertEqual(result["stone"], 0)
        self.assertEqual(result["source"], "ios")

    def test_an_empty_stage_meaning_last_stage_survives_deploy(self) -> None:
        self.assertEqual(self._deploy_with_live_defaults({"stage": ""})["stage"], "")

    def test_a_missing_or_non_string_stage_falls_back_to_1_7(self) -> None:
        for live in ({}, {"stage": None}, {"stage": 17}, {"stage": ["CE-6"]}):
            with self.subTest(live=live):
                result = self._deploy_with_live_defaults(live)
                self.assertEqual(result["stage"], "1-7")
                self.assertEqual(result["medicine"], "expiring")
                self.assertEqual(result["stone"], 0)


if __name__ == "__main__":
    unittest.main()
