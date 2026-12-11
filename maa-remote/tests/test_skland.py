"""森空岛（`maa_skland`）：过期提醒、理智估算。

从原 `tests/test_maa.py` 按领域拆出；共用桩见 `_helpers.py`。
"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "tests"))

# 必须先于任何 scripts/ 模块：把 HOME 换成临时目录，碰真实 home / 外网当场炸。
import _isolation  # noqa: E402
import _helpers  # noqa: E402
import maa_common  # noqa: E402
import maa_copilot  # noqa: E402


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


class SklandDailyHealthTests(unittest.TestCase):
    """森空岛过期：每个北京日在频道里提醒一次，直到恢复。"""

    def _check(self, *, skland, error=None, at=None):
        import maa_skland

        notices: list[tuple[str, str]] = []
        with tempfile.TemporaryDirectory() as raw:
            path = Path(raw) / "skland.json"
            if skland is not None:
                maa_common.atomic_write_json(path, skland)
            with patch.object(maa_skland, "SKLAND_PATH", path), \
                 patch.object(maa_copilot, "ensure_private_dirs"), \
                 patch.object(maa_skland, "refresh_roster", side_effect=error,
                              return_value={}):
                status = maa_skland.daily_health_check(
                    lambda title, body: notices.append((title, body)), at
                )
            stored = json.loads(path.read_text("utf-8"))
        return status, notices, stored

    AT = datetime(2026, 10, 12, 7, 50, tzinfo=maa_common.BEIJING)

    def test_an_expired_login_is_announced_with_the_fix(self) -> None:
        status, notices, stored = self._check(
            skland={"hg_token": "t"},
            error=RuntimeError("cred 过期且重认证失败；请在本机终端运行 ... link"),
            at=self.AT,
        )
        self.assertEqual(status, "notified")
        self.assertEqual(len(notices), 1)
        self.assertIn("过期", notices[0][0])
        self.assertIn("maa_skland.py link", notices[0][1])
        self.assertEqual(stored["health_checked_on"], "2026-10-12")
        self.assertEqual(stored["hg_token"], "t")

    def test_only_one_notice_per_day(self) -> None:
        status, notices, _ = self._check(
            skland={"hg_token": "t", "health_checked_on": "2026-10-12"},
            error=RuntimeError("过期"), at=self.AT,
        )
        self.assertEqual(status, "checked")
        self.assertEqual(notices, [])

    def test_the_next_day_reminds_again(self) -> None:
        status, notices, _ = self._check(
            skland={"hg_token": "t", "health_checked_on": "2026-10-11"},
            error=RuntimeError("cred 过期"), at=self.AT,
        )
        self.assertEqual(status, "notified")
        self.assertEqual(len(notices), 1)

    def test_a_healthy_login_stays_quiet(self) -> None:
        status, notices, stored = self._check(skland={"hg_token": "t"}, at=self.AT)
        self.assertEqual(status, "ok")
        self.assertEqual(notices, [])
        self.assertEqual(stored["health_checked_on"], "2026-10-12")

    def test_a_failed_discord_post_leaves_the_day_unchecked(self) -> None:
        import maa_skland

        with tempfile.TemporaryDirectory() as raw:
            path = Path(raw) / "skland.json"
            maa_common.atomic_write_json(path, {"hg_token": "t"})

            def notify(_t, _b):
                raise RuntimeError("discord down")

            with patch.object(maa_skland, "SKLAND_PATH", path), \
                 patch.object(maa_skland, "refresh_roster",
                              side_effect=RuntimeError("过期")):
                with self.assertRaises(RuntimeError):
                    maa_skland.daily_health_check(notify, self.AT)
            self.assertNotIn("health_checked_on", json.loads(path.read_text("utf-8")))

    def test_a_successful_refresh_clears_the_stale_error(self) -> None:
        import maa_skland

        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            path = root / "skland.json"
            maa_common.atomic_write_json(
                path, {"hg_token": "t", "cred": "c", "sign_token": "s", "uid": "1",
                       "last_error": "cred 过期"}
            )
            with patch.object(maa_skland, "SKLAND_PATH", path), \
                 patch.object(maa_skland, "ROSTER_PATH", root / "roster.json"), \
                 patch.object(maa_skland, "fetch_roster",
                              return_value={"chars": {}, "activity_progress": {}}):
                maa_skland.refresh_roster()
            self.assertNotIn("last_error", json.loads(path.read_text("utf-8")))


class SklandSanityEstimateTests(unittest.TestCase):
    def test_regeneration_counts_from_the_last_change_not_from_the_read(self) -> None:
        """2026-10-20：06:30 读到 current=28、lastApAddTime=前一天 18:24，实际是 164。"""
        tz = timezone(timedelta(hours=8))
        last_add = datetime(2026, 10, 19, 18, 24, 58, tzinfo=tz)
        read_at = datetime(2026, 10, 20, 6, 30, 0, tzinfo=tz)
        snapshot = {"current": 28, "max": 208,
                    "last_ap_add_at": int(last_add.timestamp()),
                    "server_current_at": int(read_at.timestamp())}
        self.assertEqual(maa_copilot.estimated_sanity(snapshot, read_at), 28 + 120)
        at_eight = datetime(2026, 10, 20, 8, 1, 10, tzinfo=tz)  # MAA 读到 164 的时刻
        self.assertEqual(maa_copilot.estimated_sanity(snapshot, at_eight), 164)
        self.assertTrue(maa_copilot.sanity_preflight({"sanity": snapshot}, 30, read_at)["enough"])

    def test_link_command_follows_scripts_dir(self) -> None:
        import maa_skland

        with patch.object(maa_common, "SCRIPTS_DIR", Path.home() / ".wados-maa" / "scripts"):
            self.assertEqual(maa_skland.link_command(), "python3 ~/.wados-maa/scripts/maa_skland.py link")
        with patch.object(maa_common, "SCRIPTS_DIR", Path("/opt/custom/scripts")):
            self.assertEqual(maa_skland.link_command(), "python3 /opt/custom/scripts/maa_skland.py link")

    def test_the_estimate_never_exceeds_the_cap(self) -> None:
        snapshot = {"current": 200, "max": 208, "last_ap_add_at": 1, "server_current_at": 2}
        self.assertEqual(maa_copilot.estimated_sanity(snapshot), 208)


class SklandSanityRefreshTests(unittest.TestCase):
    """App 手动拉理智（`POST /api/v1/sanity/refresh`）：间隔内读过就不重复打森空岛。"""

    TZ = timezone(timedelta(hours=8))
    AT = datetime(2026, 12, 11, 13, 0, 0, tzinfo=TZ)

    def _roster(self, root: Path, fetched_at: datetime, *, sanity: bool = True) -> Path:
        path = root / "roster.json"
        doc = {"fetched_at": fetched_at.isoformat(), "chars": {}}
        if sanity:
            doc["sanity"] = {"current": 10, "max": 135, "last_ap_add_at": 1, "server_current_at": 2}
        maa_common.atomic_write_json(path, doc)
        return path

    def test_a_fresh_roster_is_reused(self) -> None:
        import maa_skland

        with tempfile.TemporaryDirectory() as raw:
            path = self._roster(Path(raw), self.AT - timedelta(seconds=30))
            with patch.object(maa_skland, "ROSTER_PATH", path), \
                 patch.object(maa_skland, "refresh_roster") as refresh:
                fetched, roster = maa_skland.refresh_if_stale(60, self.AT)
        self.assertFalse(fetched)
        self.assertEqual(roster["sanity"]["current"], 10)
        refresh.assert_not_called()

    def test_an_old_roster_is_read_again(self) -> None:
        """游戏里吃了药：上次读是几分钟前，这次必须重读。"""
        import maa_skland

        with tempfile.TemporaryDirectory() as raw:
            path = self._roster(Path(raw), self.AT - timedelta(minutes=5))
            with patch.object(maa_skland, "ROSTER_PATH", path), \
                 patch.object(maa_skland, "refresh_roster", return_value={"sanity": {"current": 130}}) as refresh:
                fetched, roster = maa_skland.refresh_if_stale(60, self.AT)
        self.assertTrue(fetched)
        self.assertEqual(roster["sanity"]["current"], 130)
        refresh.assert_called_once()

    def test_a_roster_without_sanity_is_read_again(self) -> None:
        import maa_skland

        with tempfile.TemporaryDirectory() as raw:
            path = self._roster(Path(raw), self.AT, sanity=False)
            with patch.object(maa_skland, "ROSTER_PATH", path), \
                 patch.object(maa_skland, "refresh_roster", return_value={}) as refresh:
                fetched, _roster = maa_skland.refresh_if_stale(60, self.AT)
        self.assertTrue(fetched)
        refresh.assert_called_once()

    def test_the_action_refuses_without_a_linked_account(self) -> None:
        import maa_action
        import maa_skland

        with patch.object(maa_skland, "load_skland_state", return_value=None):
            reply = maa_action.skland_refresh()
        self.assertFalse(reply[0])
        self.assertEqual(reply.code, "skland_unlinked")

    def test_the_action_turns_a_read_failure_into_a_receipt(self) -> None:
        import maa_action
        import maa_skland

        with patch.object(maa_skland, "load_skland_state", return_value={"hg_token": "t"}), \
             patch.object(maa_skland, "refresh_if_stale", side_effect=RuntimeError("cred 过期")):
            reply = maa_action.skland_refresh()
        self.assertFalse(reply[0])
        self.assertEqual(reply.code, "skland_failed")
        self.assertIn("cred 过期", reply.detail)

    def test_the_action_reports_whether_it_read(self) -> None:
        import maa_action
        import maa_skland

        with patch.object(maa_skland, "load_skland_state", return_value={"hg_token": "t"}), \
             patch.object(maa_skland, "refresh_if_stale", return_value=(True, {})):
            reply = maa_action.skland_refresh()
        self.assertTrue(reply[0])
        self.assertEqual(reply.code, "sanity_refreshed")
        with patch.object(maa_skland, "load_skland_state", return_value={"hg_token": "t"}), \
             patch.object(maa_skland, "refresh_if_stale", return_value=(False, {})):
            reply = maa_action.skland_refresh()
        self.assertEqual(reply.code, "sanity_fresh")



if __name__ == "__main__":
    unittest.main()
