"""按场次 id 打包证据 `tools/evidence_pack.py`（DEV_GUIDE §0.6）：收哪些、缺什么、脱敏。

在临时目录里造一个假的运行根目录和假的 MaaCore debug 目录，不碰线上。
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
import zipfile
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "tests"))
sys.path.insert(0, str(ROOT / "tools"))

# 必须先于任何 scripts/ 模块：把 HOME 换成临时目录，碰真实 home / 外网当场炸。
import _isolation  # noqa: E402
import evidence_pack  # noqa: E402

BJ = evidence_pack.BEIJING
RUN_ID = "2026-11-28-am-080001"
OTHER_ID = "2026-11-28-am-093000"
BARK_KEY = "BarkDeviceKey123456xyz"
AES_KEY = "AesKey0123456789abcdefABCDEF0123"
FULL_TOKEN = "PairFullToken_abcdefghijklmnopqrstuvwxyz0123"
HG_TOKEN = "HgTokenValue1234567890ab"
SIGN_TOKEN = "SklandSignToken0123456789abcdef0"
CHANNEL_ID = "123456789012345678"
PEM = "-----BEGIN PRIVATE KEY-----\nMIIEvQIBADANBgkqhkiG9w0BAQEFAASC\n-----END PRIVATE KEY-----\n"
SECRETS = (BARK_KEY, AES_KEY, FULL_TOKEN, HG_TOKEN, SIGN_TOKEN, CHANNEL_ID)


def tearDownModule() -> None:
    _isolation.assert_shared_home_clean()


def _bj(hour: int, minute: int, second: int = 0) -> datetime:
    return datetime(2026, 11, 28, hour, minute, second, tzinfo=BJ)


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _dump(path: Path, value: object) -> None:
    _write(path, json.dumps(value, ensure_ascii=False))


def _row(run_id: str, start: datetime, end: datetime, status: str, **extra: object) -> dict:
    row = {
        "schema_version": 1,
        "id": run_id,
        "kind": "daily",
        "phase": "am",
        "stage": "OS-9",
        "started_at": start.isoformat(),
        "finished_at": end.isoformat(),
        "status": status,
        "failure": "inventory" if status == "failed" else None,
    }
    row.update(extra)
    return row


class FakeHome:
    """假的运行根目录（`--home`）和 MaaCore debug 目录。"""

    def __init__(self, case: unittest.TestCase) -> None:
        raw = tempfile.TemporaryDirectory()
        case.addCleanup(raw.cleanup)
        base = Path(raw.name)
        self.home = base / "home"
        self.debug = base / "maa-debug"
        self.out = base / "out"
        runs = self.home / "state/maa/runs"
        self.runs = runs
        rows = [
            _row(RUN_ID, _bj(8, 0, 1), _bj(8, 29, 25), "failed",
                 report=str(runs / f"{RUN_ID}-report.json"), progress=str(runs / f"{RUN_ID}.progress.json"),
                 log=str(runs / f"{RUN_ID}.log")),
            _row(OTHER_ID, _bj(9, 30), _bj(9, 40), "success", log=None),
            _row("2026-11-27-pm-220007", datetime(2026, 11, 27, 22, 0, 7, tzinfo=BJ),
                 datetime(2026, 11, 27, 22, 0, 9, tzinfo=BJ), "skipped", phase="pm", log=None),
        ]
        _write(runs / "index.jsonl", "".join(json.dumps(row) + "\n" for row in rows) + "坏行\n")
        _dump(runs / f"{RUN_ID}-report.json",
              {"embeds": [{"title": "早场", "url": f"https://api.day.app/{BARK_KEY}/x"}]})
        _dump(runs / f"{RUN_ID}.progress.json",
              {"schema_version": 1, "steps": [{"key": "startup", "label": "启动游戏", "state": "done"}]})
        _write(runs / f"{RUN_ID}.log", f"[启动国服] Completed\nAuthorization: Bearer {FULL_TOKEN}\n掉落 {AES_KEY}\n")
        _dump(runs / f"{RUN_ID}.json", {"run_id": RUN_ID, "plan": {"stage": "OS-9"}})
        _write(runs / f"{RUN_ID}-salvage.log", "补跑\n")
        _write(runs / "2026-11-28-am.log", "同日旧格式的另一场\n")
        _write(runs / f"{OTHER_ID}.log", "另一场\n")
        state = self.home / "state/maa"
        _write(state / "skip_log.jsonl",
               json.dumps({"schema_version": 1, "date": "2026-11-28", "phase": "am", "skip": True, "entry": "ios"}) + "\n"
               + json.dumps({"schema_version": 1, "date": "2026-11-28", "phase": "pm", "skip": True, "entry": "gui"}) + "\n")
        _dump(state / "config.json", {"schema_version": 1, "channel_id": CHANNEL_ID, "fight_times": 0,
                                      "session_schedule": {"am": "08:00"}})
        _dump(state / "depot.json", {"items": {"mod_unlock_token": {"quantity": 4470}}})
        _dump(state / "last_run.json", {"run_id": RUN_ID, "status": "failed", "thread_id": None})
        _write(state / "copilot/hg_token.txt", HG_TOKEN + "\n")
        _dump(state / "copilot/skland.json", {"hg_token": HG_TOKEN, "sign_token": SIGN_TOKEN, "uid": "1"})
        daemon = self.home / "daemon"
        _dump(daemon / "scheduler.json", {"schema_version": 1, "jobs": {"daily_am": {"last_status": "ok"}}})
        _dump(daemon / "secrets.json", {"bark_device_key": BARK_KEY, "bark_aes_key": AES_KEY,
                                        "full_token_sha256": "f" * 64})
        _write(daemon / "initial-pairing.txt", f"token: {FULL_TOKEN}\n")
        _write(daemon / "tls/key.pem", PEM)
        _write(self.home / "logs/daemon.log", f"started\nbark {BARK_KEY}\n{PEM}token={HG_TOKEN}\n")
        _write(self.debug / "asst.log", "".join([
            "[2026-11-28 07:50:00.000][INF] 窗口前\n",
            "[2026-11-28 07:56:00.000][INF] 窗口里第一行\n",
            "续行没有时间戳\n",
            "[2026-11-28 08:20:00.000][INF] Fight 一把\n",
            "[2026-11-28 08:40:00.000][INF] 窗口后\n",
        ]))
        inside = self.debug / "drops/2026.11.28-08.14.36.208_raw.png"
        outside = self.debug / "drops/2026.11.27-08.03.30.0_raw.png"
        for path, moment in ((inside, _bj(8, 14, 36)), (outside, _bj(6, 0))):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"\x89PNG fake")
            os.utime(path, (moment.timestamp(), moment.timestamp()))

    def build(self, query: str = RUN_ID) -> tuple:
        return evidence_pack.build_pack(
            self.home, query, margin=timedelta(minutes=5), debug_dir=self.debug, log_tz=BJ,
            now=_bj(16, 0),
        )


class BuildPackTests(unittest.TestCase):
    def setUp(self) -> None:
        self.fake = FakeHome(self)

    def test_collects_run_artifacts_and_shared_state(self) -> None:
        files, manifest = self.fake.build()
        expected = {
            f"{RUN_ID}/index_row.json",
            f"{RUN_ID}/runs/{RUN_ID}-report.json",
            f"{RUN_ID}/runs/{RUN_ID}.progress.json",
            f"{RUN_ID}/runs/{RUN_ID}.log",
            f"{RUN_ID}/runs/{RUN_ID}.json",
            f"{RUN_ID}/runs/{RUN_ID}-salvage.log",
            f"{RUN_ID}/skip_log.jsonl",
            f"{RUN_ID}/last_run.json",
            f"{RUN_ID}/maacore/asst.log",
            f"{RUN_ID}/maacore-debug/drops/2026.11.28-08.14.36.208_raw.png",
            "shared/config.json",
            "shared/scheduler.json",
            "shared/depot.json",
            "shared/daemon.log",
            "MANIFEST.md",
            "manifest.json",
        }
        self.assertTrue(expected <= set(files), expected - set(files))
        # 同日旧格式那一场、另一场的产物、过窗的截图都不带
        self.assertNotIn(f"{RUN_ID}/runs/2026-11-28-am.log", files)
        self.assertFalse([name for name in files if OTHER_ID in name or "2026.11.27" in name])
        self.assertEqual([run["id"] for run in manifest["runs"]], [RUN_ID])

    def test_missing_items_are_listed_with_reason(self) -> None:
        files, manifest = self.fake.build()
        whats = " ".join(item["what"] for item in manifest["missing"])
        self.assertIn("主页截图", whats)  # 没造 runs/<id>.png
        self.assertIn("shared/upstream.json", whats)
        manifest_md = files["MANIFEST.md"].decode()
        self.assertIn("## 缺了什么", manifest_md)
        self.assertIn("主页截图", manifest_md)
        self.assertIn("secrets.json", manifest_md)  # 故意不收的也写明

    def test_asst_log_is_cut_to_the_run_window(self) -> None:
        files, _ = self.fake.build()
        text = files[f"{RUN_ID}/maacore/asst.log"].decode()
        self.assertIn("窗口里第一行", text)
        self.assertIn("续行没有时间戳", text)
        self.assertIn("Fight 一把", text)
        self.assertNotIn("窗口前", text)
        self.assertNotIn("窗口后", text)

    def test_skip_log_keeps_only_same_day_and_phase(self) -> None:
        files, _ = self.fake.build()
        lines = files[f"{RUN_ID}/skip_log.jsonl"].decode().splitlines()
        self.assertEqual([json.loads(line)["phase"] for line in lines], ["am"])

    def test_date_and_phase_takes_every_run(self) -> None:
        _, manifest = self.fake.build("2026-11-28-am")
        self.assertEqual([run["id"] for run in manifest["runs"]], [RUN_ID, OTHER_ID])

    def test_unknown_run_raises_lookup_error(self) -> None:
        with self.assertRaises(LookupError):
            self.fake.build("2026-11-29-am")

    def test_skipped_run_explains_why_artifacts_are_missing(self) -> None:
        _, manifest = self.fake.build("2026-11-27-pm-220007")
        reasons = {item["why"] for item in manifest["missing"] if "2026-11-27-pm-220007 的" in item["what"]}
        self.assertIn("跳过的场没开游戏，本来就没有", reasons)


class RedactionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.fake = FakeHome(self)

    def test_no_secret_reaches_the_pack(self) -> None:
        files, _ = self.fake.build()
        blob = b"".join(files.values())
        for secret in SECRETS:
            self.assertNotIn(secret.encode(), blob, secret)
        self.assertNotIn(b"PRIVATE KEY", blob)
        for name in files:
            self.assertNotIn("secrets.json", name)
            self.assertNotIn("pairing", name)
            self.assertNotIn("tls", name)
            self.assertNotIn("hg_token", name)

    def test_sensitive_fields_are_masked_but_labels_stay(self) -> None:
        files, _ = self.fake.build()
        config = json.loads(files["shared/config.json"])
        self.assertEqual(config["channel_id"], evidence_pack.MASK)
        self.assertEqual(config["fight_times"], 0)
        progress = json.loads(files[f"{RUN_ID}/runs/{RUN_ID}.progress.json"])
        self.assertEqual(progress["steps"][0]["key"], "startup")
        # depot 的键是游戏物品 id，不按字段名掩码
        depot = json.loads(files["shared/depot.json"])
        self.assertEqual(depot["items"]["mod_unlock_token"], {"quantity": 4470})
        self.assertIsNone(json.loads(files[f"{RUN_ID}/last_run.json"])["thread_id"])

    def test_redact_json_masks_nested_keys(self) -> None:
        value = {"a": {"bark_device_key": "x", "api_token": "y", "list": [{"password": "z"}]}, "empty_token": None}
        out = evidence_pack.redact_json(value)
        self.assertEqual(out["a"]["bark_device_key"], evidence_pack.MASK)
        self.assertEqual(out["a"]["api_token"], evidence_pack.MASK)
        self.assertEqual(out["a"]["list"][0]["password"], evidence_pack.MASK)
        self.assertIsNone(out["empty_token"])

    def test_text_shapes_are_scrubbed_without_known_secrets(self) -> None:
        scrub = evidence_pack.Scrubber([]).text
        self.assertNotIn("abcdefgh12345678", scrub("Authorization: Bearer abcdefgh12345678"))
        self.assertNotIn("DEVKEY9876", scrub("GET https://api.day.app/DEVKEY9876/title"))
        self.assertNotIn("qwertyuiop", scrub("https://x.test/a?token=qwertyuiop&b=1"))
        self.assertNotIn("zzzzzzzz", scrub('{"full_token": "zzzzzzzz"}'))
        self.assertNotIn("MIIE", scrub(PEM))
        self.assertEqual(scrub("[刷理智] Completed"), "[刷理智] Completed")

    def test_leftover_secret_refuses_to_pack(self) -> None:
        with mock.patch.object(evidence_pack.Scrubber, "text", lambda self, value: value):
            with self.assertRaises(evidence_pack.LeakError) as caught:
                self.fake.build()
        self.assertNotIn(BARK_KEY, str(caught.exception))  # 报错里也不回显原文


class RunFilesTests(unittest.TestCase):
    def test_old_style_id_does_not_take_newer_runs(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            runs = Path(raw)
            for name in ("2026-11-25-am.log", "2026-11-25-am-report.json", "2026-11-25-am-080007.log",
                         "2026-11-25-amx.log"):
                (runs / name).write_text("x")
            names = [path.name for path in evidence_pack.run_files(runs, "2026-11-25-am")]
        self.assertEqual(names, ["2026-11-25-am-report.json", "2026-11-25-am.log"])


class MainTests(unittest.TestCase):
    def setUp(self) -> None:
        self.fake = FakeHome(self)

    def _main(self, *argv: str) -> tuple:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = evidence_pack.main(list(argv))
        return code, out.getvalue(), err.getvalue()

    def test_writes_zip_outside_home(self) -> None:
        code, out, _ = self._main(RUN_ID, "--home", str(self.fake.home), "--out", str(self.fake.out),
                                  "--maa-debug-dir", str(self.fake.debug))
        self.assertEqual(code, 0)
        zips = list(self.fake.out.glob("evidence-*.zip"))
        self.assertEqual(len(zips), 1)
        self.assertIn(str(zips[0]), out)
        with zipfile.ZipFile(zips[0]) as archive:
            names = archive.namelist()
        self.assertTrue(all(name.startswith(zips[0].stem + "/") for name in names))
        self.assertIn(f"{zips[0].stem}/MANIFEST.md", names)

    def test_refuses_out_dir_inside_home(self) -> None:
        before = sorted(str(path) for path in self.fake.home.rglob("*"))
        code, _, err = self._main(RUN_ID, "--home", str(self.fake.home), "--out", str(self.fake.home / "x"),
                                  "--maa-debug-dir", str(self.fake.debug))
        self.assertEqual(code, 2)
        self.assertIn("只读", err)
        self.assertEqual(sorted(str(path) for path in self.fake.home.rglob("*")), before)

    def test_unknown_run_exits_1(self) -> None:
        code, _, err = self._main("2026-01-01-am", "--home", str(self.fake.home), "--out", str(self.fake.out),
                                  "--maa-debug-dir", str(self.fake.debug))
        self.assertEqual(code, 1)
        self.assertIn("没有", err)
        self.assertFalse(self.fake.out.exists())


if __name__ == "__main__":
    unittest.main()
