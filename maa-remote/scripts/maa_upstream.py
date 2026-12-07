#!/usr/bin/env python3
"""上游更新（maa-cli / MaaCore / MaaResource）的**唯一实现**（K17–K20，不变量 #60）。

两个调用方共用这里：

- 07:50 早场计划卡（`maa_plan_card.check_and_update_upstream()`）：只做 Discord 那部分；
- Wado's MAA：`maa_action.py upstream status [--online]` / `upstream update`。

更新期间持有 `run.lock`（持有者 `update`），抢不到就跳过，不和日常、抄作业抢 maa-cli。
分步结果写 `state/maa/upstream.json`（带 `schema_version`），`last_run.json` 的
`resource_update_*` 照旧写，战报和计划卡不用改。

全库只有这个文件会调 `maa update` / `maa hot-update` / `brew upgrade`（有单测守着）。

2026-12-02 起还管两件事：

- **游戏客户端版本**（`client.json`）：计划卡查 App Store 最新版本记下来，日常在游戏弹
  「客户端版本已过时」时记一笔「已确认过时」。本机装的版本号一变，那一笔自动失效，
  不设「暂停」开关（`client_outdated_reason()`）。
- **开跑前自愈**（`heal_interrupted_update()`）：上次更新断在半路就在调用方的 `run.lock`
  里重跑一次 MaaCore + 资源更新，MaaResource 的 git 残局先恢复到本地最近的完整版本。

命令行（worker，由 `maa_action.py upstream update` 脱离会话派发）::

    maa_upstream.py update <source>
"""

from __future__ import annotations

import json
import os
import plistlib
import re
import shutil
import subprocess
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Mapping
import tempfile
import urllib.error
import urllib.request

from maa_common import (
    BEIJING,
    CONFIG_PATH,
    CONFIG_SCHEMA_VERSION,
    HERMES_HOME,
    MAA_CONFIG_DIR,
    STATE_DIR,
    WADOS_MAA_HOME,
    Config,
    atomic_write_json,
    check_schema,
    load_config,
    load_json,
    lock_holder_text,
    maa_subprocess_env,
    merge_last_run,
    now_beijing,
    run_lock,
    run_lock_holder,
    session_label,
    session_within,
    state_lock,
)

UPSTREAM_PATH = STATE_DIR / "upstream.json"
UPSTREAM_SCHEMA_VERSION = 1
UPSTREAM_STAGE_OVERLAY_ROOT = STATE_DIR / "upstream_resource"
UPSTREAM_STAGE_OVERLAY_DIR = UPSTREAM_STAGE_OVERLAY_ROOT / "tasks" / "Stages"
UPSTREAM_STAGE_NAV_URL = (
    "https://raw.githubusercontent.com/MaaAssistantArknights/"
    "MaaAssistantArknights/dev-v2/resource/tasks/Stages/{prefix}.json"
)
UPSTREAM_STAGE_NAV_TIMEOUT = 20
UPSTREAM_STAGE_NAV_MAX_BYTES = 256 * 1024
CLIENT_PATH = STATE_DIR / "client.json"
CLIENT_SCHEMA_VERSION = 1
# Apple 的公开查询接口：国区按 bundle id 查 App Store 上架的版本号，不用登录。
APPSTORE_LOOKUP_URL = "https://itunes.apple.com/cn/lookup?bundleId={bundle}"
APPSTORE_TIMEOUT = 15
# 「已确认过时」那句说明的开头；日常按它把失败归到 `client_outdated`（不是「上游状态不对」）。
CLIENT_OUTDATED_PREFIX = "游戏客户端"
DEFAULT_MAA_CLI_FORMULA = "MaaAssistantArknights/tap/maa-cli"
MAA_RESOURCE_REMOTE = "https://github.com/MaaAssistantArknights/MaaResource.git"
MAA_DATA_DIR = Path.home() / "Library" / "Application Support" / "com.loong.maa"
MAA_CACHE_DIR = Path.home() / "Library" / "Caches" / "com.loong.maa"
LIVE_HOME = Path.home() / ".wados-maa"
# 过渡别名，兼容老测试引用。
LIVE_HERMES_HOME = LIVE_HOME
# K18：「已经更新过」= 本游戏日（北京时间 04:00 换日）成功更新过一次。
GAME_DAY_RESET = timedelta(hours=4)
DEFAULT_BLACKOUT_MINUTES = 30
SOURCE_LABELS = {
    "plan_card": "07:50 计划卡",
    "gui": "Wado's MAA",
    "ios": "Wado's MAA (iOS)",
    "manual": "终端",
    "activity_watch": "活动监控（等上游适配）",
    "self_heal": "开跑前自愈",
}
# `cli.toml` 里必须钉住的几项（spike §5 V10）：值按 TOML 原文比。
PINNED_CLI_TOML = {
    ("core", "channel"): '"Beta"',
    ("resource", "backend"): '"git"',
    ("resource", "auto_update"): "false",
}
_VERSION_RE = re.compile(r"(?im)^(maa-cli|MaaCore|maa)\s+(v?\d+\.\d+\.\d+\S*)")
_TOML_SECTION_RE = re.compile(r"^\s*\[([A-Za-z0-9_.-]+)\]\s*(?:#.*)?$")
_TOML_KEY_RE = re.compile(r"^\s*([A-Za-z0-9_-]+)\s*=\s*(.+?)\s*(?:#.*)?$")
_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
_STAGE_PREFIX_RE = re.compile(r"^[A-Za-z]{1,8}$")


# ---------------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------------


def game_day_start(at: datetime | None = None) -> datetime:
    moment = (at or now_beijing()).astimezone(BEIJING)
    start = moment.replace(hour=4, minute=0, second=0, microsecond=0)
    return start if moment >= start else start - timedelta(days=1)


def parse_maa_versions(output: str) -> tuple[str, str]:
    """Return ``(maa-cli version, MaaCore version)`` from ``maa version`` output."""
    cli = ""
    core = ""
    for match in _VERSION_RE.finditer(output or ""):
        version = match.group(2)
        if not version.lower().startswith("v"):
            version = f"v{version}"
        if match.group(1).lower() == "maacore":
            core = version
        else:
            cli = version
    return cli, core


def format_update_summary(result: Mapping[str, Any]) -> str:
    """One Discord field for today's maa-cli / MaaCore check."""
    if result.get("status") == "skipped":
        return str(result.get("summary") or "今天跳过了上游更新")
    if not result.get("ok"):
        detail = str(result.get("detail") or "未知错误").strip()
        first = detail.splitlines()[0] if detail else "未知错误"
        return f"今天检查失败：{first[:300]}"

    def _line(label: str, before: str, after: str) -> tuple[bool, str]:
        before = before or "未知"
        after = after or before
        if before != after:
            return True, f"{label} {before} → {after}"
        return False, f"{label} {after}"

    cli_changed, cli_text = _line(
        "maa-cli", str(result.get("cli_before") or ""), str(result.get("cli_after") or "")
    )
    core_changed, core_text = _line(
        "MaaCore", str(result.get("core_before") or ""), str(result.get("core_after") or "")
    )
    if result.get("changed") or cli_changed or core_changed:
        return f"今天已更新：{cli_text}；{core_text}"
    return f"今天已检查，无新版本（{cli_text} · {core_text}）"


def _combined_output(stdout: str, stderr: str) -> str:
    return "\n".join(part for part in (stdout, stderr) if part)


def _run_captured(
    argv: list[str],
    *,
    env: dict[str, str] | None,
    timeout: int,
) -> tuple[int, str, str]:
    try:
        result = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            check=False,
            timeout=timeout,
            env=env,
            stdin=subprocess.DEVNULL,
        )
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        return 1, "", f"{type(exc).__name__}: {exc}"
    return result.returncode, (result.stdout or "").strip(), (result.stderr or "").strip()


def _brew_env(config: Config, *, auto_update: bool = True) -> dict[str, str]:
    """brew 的环境：带代理、PATH 补全（`maa_subprocess_env`），关掉提示。"""
    env = maa_subprocess_env(config, keep_proxy=True)
    env["HOMEBREW_NO_ENV_HINTS"] = "1"
    if not auto_update:
        env["HOMEBREW_NO_AUTO_UPDATE"] = "1"
    return env


def _brew(env: Mapping[str, str]) -> str | None:
    # GUI 从 Finder 起时 PATH 没有 /opt/homebrew/bin：按补全后的 PATH 找。
    return shutil.which("brew", path=env.get("PATH"))


def _formula(config: Config) -> str:
    return str(config.get("maa_cli_formula", DEFAULT_MAA_CLI_FORMULA)).strip()


def _maa_bin(config: Config) -> str:
    return str(config.get("maa_bin", "/opt/homebrew/bin/maa"))


def is_live_home() -> bool:
    try:
        current = HERMES_HOME if HERMES_HOME != WADOS_MAA_HOME else WADOS_MAA_HOME
        return current.resolve() == LIVE_HOME.resolve()
    except OSError:
        return False


# ---------------------------------------------------------------------------
# 游戏客户端版本（PlayCover 里装的 vs App Store 上的）
# ---------------------------------------------------------------------------


def version_key(text: str) -> tuple[int, ...]:
    """`2.8.01` → `(2, 8, 1)`；认不出的段当 0。比大小用。"""
    return tuple(int(part) if part.isdigit() else 0 for part in re.findall(r"\d+", str(text or ""))[:4])


def installed_client_version(config: Config) -> str:
    """PlayCover 里明日方舟的版本号（`Info.plist` 的 `CFBundleShortVersionString`）；读不到是空串。"""
    import maa_playcover

    try:
        with (maa_playcover.app_path(config) / "Info.plist").open("rb") as handle:
            info = plistlib.load(handle)
    except (OSError, ValueError, RuntimeError, plistlib.InvalidFileException):
        return ""
    return str(info.get("CFBundleShortVersionString") or "")[:40] if isinstance(info, dict) else ""


def appstore_client_version(config: Config, timeout: int = APPSTORE_TIMEOUT) -> tuple[str, str]:
    """`(App Store 上的版本号, 查不到的原因)`。只发一个只读请求，不抛。"""
    import maa_playcover

    try:
        url = APPSTORE_LOOKUP_URL.format(bundle=maa_playcover.bundle_id(config))
        request = urllib.request.Request(url, headers={"User-Agent": "maa-remote"})
        with urllib.request.urlopen(request, timeout=timeout) as response:
            data = json.loads(response.read(1024 * 1024).decode("utf-8"))
        version = str(data["results"][0]["version"])[:40]
    except Exception as exc:  # noqa: BLE001 — (c) 网络 / 格式问题只记原因，不挡计划卡
        return "", f"App Store 版本查不到：{type(exc).__name__}: {exc}"[:200]
    return version, ""


def load_client() -> dict[str, Any]:
    raw = check_schema("client.json", load_json(CLIENT_PATH, {}), CLIENT_SCHEMA_VERSION, strict=False)
    return raw if isinstance(raw, dict) else {}


def _write_client(record: dict[str, Any]) -> None:
    atomic_write_json(CLIENT_PATH, {**record, "schema_version": CLIENT_SCHEMA_VERSION})


def check_client_version(config: Config, at: datetime | None = None) -> dict[str, Any]:
    """计划卡调：查 App Store、记进 `client.json`，返回 `{installed, store, behind, error}`。

    `behind` = App Store 上的版本比本机新。商店先放出新版、服务器还认旧客户端的情况有，
    所以它只用来**提醒**，不挡开打；挡开打的只有游戏真弹出「已过时」（`mark_client_outdated()`）。
    """
    moment = at or now_beijing()
    installed = installed_client_version(config)
    store, error = appstore_client_version(config)
    record = load_client()
    record.update(installed=installed, checked_at=moment.isoformat(), check_error=error or None)
    if store:
        record["store_version"] = store
    _write_client(record)
    known = str(record.get("store_version") or "")
    behind = bool(installed and known and version_key(known) > version_key(installed))
    return {"installed": installed, "store": known, "behind": behind, "error": error}


def mark_client_outdated(config: Config, at: datetime | None = None) -> str:
    """游戏弹了「客户端版本已过时」：记下是哪个本机版本过时了，返回那个版本号。"""
    installed = installed_client_version(config)
    record = load_client()
    record["outdated"] = {
        "installed": installed,
        "detected_at": (at or now_beijing()).isoformat(),
    }
    _write_client(record)
    return installed


def client_outdated_reason(config: Config) -> str:
    """本机这个版本已被游戏确认过时 → 一句说明（以 `CLIENT_OUTDATED_PREFIX` 开头）；否则空串。

    只读：装了新版本（版本号变了）这一笔就自然失效，什么都不用清。
    """
    outdated = load_client().get("outdated")
    if not isinstance(outdated, dict):
        return ""
    installed = installed_client_version(config)
    if not installed or installed != outdated.get("installed"):
        return ""
    store = str(load_client().get("store_version") or "")
    hint = f"（App Store 最新 {store}）" if store and store != installed else ""
    return f"{CLIENT_OUTDATED_PREFIX} {installed} 已过时{hint}，先在 PlayCover 装新版本"


# ---------------------------------------------------------------------------
# 版本信号（全部离线、只读）
# ---------------------------------------------------------------------------


def read_maa_versions(config: Config) -> tuple[str, str]:
    code, stdout, stderr = _run_captured(
        [_maa_bin(config), "version"],
        env=maa_subprocess_env(config, keep_proxy=True),
        timeout=30,
    )
    if code != 0:
        return "", ""
    return parse_maa_versions(_combined_output(stdout, stderr))


def persist_installed_versions(config: Config, cli_version: str, core_version: str) -> None:
    """在 `state_lock()` 里重读 `config.json`，只改两个版本键（G8）。调用方不得持这把锁。"""
    if not cli_version and not core_version:
        return
    with state_lock():
        current = check_schema("config.json", load_json(CONFIG_PATH, {}), CONFIG_SCHEMA_VERSION)
        if not isinstance(current, dict):
            current = {}
        if cli_version:
            current["maa_cli_version"] = cli_version
            config["maa_cli_version"] = cli_version
        if core_version:
            current["maa_core_version"] = core_version
            config["maa_core_version"] = core_version
        atomic_write_json(CONFIG_PATH, current)


def resource_head(repo: Path | None = None) -> str:
    """MaaResource 热更新层的 git HEAD。直接读 `.git`，不起子进程。"""
    git_dir = (repo or MAA_DATA_DIR / "MaaResource") / ".git"
    try:
        head = (git_dir / "HEAD").read_text(encoding="utf-8").strip()
    except OSError:
        return ""
    if _SHA_RE.match(head):
        return head
    if not head.startswith("ref: "):
        return ""
    ref = head[5:].strip()
    try:
        value = (git_dir / ref).read_text(encoding="utf-8").strip()
        if _SHA_RE.match(value):
            return value
    except OSError:
        pass
    try:
        packed = (git_dir / "packed-refs").read_text(encoding="utf-8")
    except OSError:
        return ""
    for line in packed.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[1] == ref and _SHA_RE.match(parts[0]):
            return parts[0]
    return ""


def _json_field(path: Path, key: str) -> str:
    data = load_json(path, {})
    return str(data.get(key) or "") if isinstance(data, dict) else ""


def _mtime(path: Path) -> str:
    try:
        return datetime.fromtimestamp(path.stat().st_mtime, BEIJING).isoformat()
    except OSError:
        return ""


def read_cli_toml(path: Path) -> dict[tuple[str, str], str] | None:
    """极简 TOML：只认 `[段]` 和 `键 = 值`（3.9 没有 tomllib，我们也只要三项）。"""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return None
    section = ""
    values: dict[tuple[str, str], str] = {}
    for line in text.splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        match = _TOML_SECTION_RE.match(line)
        if match:
            section = match.group(1)
            continue
        match = _TOML_KEY_RE.match(line)
        if match:
            values[(section, match.group(1))] = match.group(2)
    return values


def pinned_problems(config: Config) -> list[str]:
    """「源被改了」：maa-cli 的 `cli.toml` 不再是仓库钉住的那份（V10）。"""
    path = Path(str(config.get("maa_config_dir", MAA_CONFIG_DIR))) / "cli.toml"
    values = read_cli_toml(path)
    if values is None:
        return [f"找不到 {path}"]
    problems = []
    for (section, key), expected in PINNED_CLI_TOML.items():
        actual = values.get((section, key))
        if actual != expected:
            problems.append(f"cli.toml 的 [{section}] {key} 应为 {expected}，现在是 {actual or '（没写）'}")
    return problems


def load_upstream() -> dict[str, Any]:
    value = check_schema(
        "upstream.json", load_json(UPSTREAM_PATH, {}), UPSTREAM_SCHEMA_VERSION, strict=False
    )
    return value if isinstance(value, dict) else {}


def _write_upstream(record: dict[str, Any]) -> None:
    record["schema_version"] = UPSTREAM_SCHEMA_VERSION
    atomic_write_json(UPSTREAM_PATH, record)


def inconsistency(record: Mapping[str, Any], *, update_running: bool = False) -> str:
    """「不自洽」：上次更新换了 Core 却没让 MaaResource 跟上，或者半路断了（§11.16）。"""
    state = record.get("state")
    if state == "running" and not update_running:
        return "上次上游更新跑到一半就断了（进程被杀或机器睡了），Core 和资源可能对不上"
    if state == "done" and record.get("core_changed") and not record.get("hot_ok"):
        return (
            f"上次上游更新把 MaaCore 换成了 {record.get('core_after') or '新版'}，"
            "MaaResource 却没跟上"
        )
    return ""


def hard_block(config: Config) -> str:
    """开跑前的离线硬拒（spike §6(c) 方案 B）：只认「源被改了」和「不自洽」。"""
    problems = pinned_problems(config)
    if problems:
        return "maa-cli 的更新源被改了：" + "；".join(problems) + "。跑一次 deploy.py 恢复"
    holder = run_lock_holder()
    return inconsistency(
        load_upstream(), update_running=bool(holder and holder.get("holder") == "update")
    )


def update_gate(config: Config, at: datetime | None = None) -> str:
    """GUI / 终端触发更新前的闸门；07:50 计划卡那一趟不走这里。空串 = 放行。"""
    if not is_live_home():
        # 开发副本只检查不更新：maa-cli 的目录全机共用，副本的 run.lock 挡不住线上。
        return "开发副本只检查、不更新游戏资源：这台电脑只有一份游戏资源，正式环境也在用"
    minutes = max(
        0, int(config.get("manual_run_blackout_minutes", DEFAULT_BLACKOUT_MINUTES))
    )
    hit = session_within(config, minutes, at or now_beijing()) if minutes else None
    if hit:
        return f"{session_label(config, hit[0])} 就要开始了（不到 {minutes} 分钟），先别更新"
    return ""


# ---------------------------------------------------------------------------
# 三步更新
# ---------------------------------------------------------------------------


def brew_outdated(config: Config, brew: str, timeout: int) -> tuple[bool | None, str]:
    """`(有没有新版, 说明)`；`None` = 查不出来。

    只看 `--json=v2` 的解析结果，**不看退出码**：点名查一个 formula 时有新版退出码就是 1
    （Homebrew `cmd/outdated.rb`），老代码把它当失败，maa-cli 停在了 0.7.5（K19）。
    """
    code, stdout, stderr = _run_captured(
        [brew, "outdated", "--json=v2", "--formula", _formula(config)],
        env=_brew_env(config, auto_update=True),
        timeout=timeout,
    )
    try:
        parsed = json.loads(stdout)
        formulae = parsed["formulae"]
        if not isinstance(formulae, list):
            raise TypeError("formulae")
    except (ValueError, KeyError, TypeError):
        return None, _combined_output(stdout, stderr) or f"brew outdated 退出码 {code}"
    if not formulae:
        return False, "maa-cli 已是最新"
    item = formulae[0] if isinstance(formulae[0], dict) else {}
    return True, f"maa-cli 有新版 {item.get('current_version') or ''}".strip()


def upgrade_maa_cli(config: Config) -> dict[str, Any]:
    """Upgrade the Homebrew maa-cli formula when a newer bottle exists."""
    timeout = max(30, int(config.get("maa_cli_update_timeout", 180)))
    brew = _brew(_brew_env(config))
    if not brew:
        return {"ok": True, "changed": False, "detail": "未找到 brew，跳过 maa-cli"}
    outdated, note = brew_outdated(config, brew, timeout)
    if outdated is None:
        return {"ok": False, "changed": False, "detail": note}
    if not outdated:
        return {"ok": True, "changed": False, "detail": note}
    code, up_out, up_err = _run_captured(
        [brew, "upgrade", "--formula", _formula(config)],
        env=_brew_env(config, auto_update=False),
        timeout=timeout,
    )
    detail = _combined_output(up_out, up_err) or note
    if code != 0:
        return {"ok": False, "changed": False, "detail": detail or f"brew upgrade 退出码 {code}"}
    return {"ok": True, "changed": True, "detail": detail or f"已升级 {_formula(config)}"}


def _maa_step(config: Config, args: list[str]) -> dict[str, Any]:
    timeout = max(30, int(config.get("resource_update_timeout", 300)))
    code, stdout, stderr = _run_captured(
        [_maa_bin(config), *args],
        env=maa_subprocess_env(config, keep_proxy=True),
        timeout=timeout,
    )
    detail = _combined_output(stdout, stderr)
    if code != 0:
        return {"ok": False, "detail": detail or f"maa {args[0]} 退出码 {code}"}
    return {"ok": True, "detail": detail}


def update_maa_core(config: Config) -> dict[str, Any]:
    """Download a newer Beta MaaCore (and bundled resources) when one exists."""
    return _maa_step(config, ["update", "--batch"])


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str] | None:
    try:
        return subprocess.run(
            ["git", "-C", str(repo), *args],
            capture_output=True, text=True, timeout=60, check=False, stdin=subprocess.DEVNULL,
        )
    except (OSError, subprocess.SubprocessError):
        return None


def repair_resource_repo(repo: Path | None = None) -> str:
    """更新被打断时 MaaResource 留下的 git 残局 → 恢复到本地最近的完整版本。返回做了什么。

    残局两种：`.git/index.lock`（git 进程被杀）、工作区里改到一半的文件。调用方持
    `run.lock`，此刻不会有别的 git 在动这个目录。MaaResource 是上游的只读镜像，本地
    不该有改动，`reset --hard HEAD` 只是把它拉回最近一次完整的提交。没有仓库就什么都不做。
    """
    repo = repo or MAA_DATA_DIR / "MaaResource"
    git_dir = repo / ".git"
    if not git_dir.is_dir():
        return ""
    notes: list[str] = []
    lock = git_dir / "index.lock"
    if lock.exists():
        lock.unlink(missing_ok=True)
        notes.append("删掉了中断留下的 index.lock")
    status = _git(repo, "status", "--porcelain", "--untracked-files=no")
    if status is not None and status.returncode == 0 and not status.stdout.strip():
        return "；".join(notes)
    reset = _git(repo, "reset", "--hard", "HEAD")
    ok = reset is not None and reset.returncode == 0
    notes.append("MaaResource 有改到一半的文件，已恢复到本地最近的完整版本" if ok
                 else "MaaResource 有改到一半的文件，恢复失败")
    return "；".join(notes)


def resource_remote_head(config: Config, timeout: int = 20) -> tuple[str, str]:
    """`(MaaResource 远端默认分支的提交号, 查不到的原因)`。只读，几 KB，不抛。"""
    code, stdout, stderr = _run_captured(
        ["git", "ls-remote", MAA_RESOURCE_REMOTE, "HEAD"],
        env=maa_subprocess_env(config, keep_proxy=True),
        timeout=timeout,
    )
    sha = (stdout.split() or [""])[0] if code == 0 else ""
    if _SHA_RE.match(sha):
        return sha, ""
    return "", (stderr or stdout or f"git ls-remote 退出码 {code}")[-200:]


def update_hot_resources(config: Config) -> dict[str, Any]:
    """Keep the MaaResource overlay compatible with the installed MaaCore."""
    repaired = repair_resource_repo()
    step = _maa_step(config, ["hot-update", "--batch"])
    if repaired:
        step["detail"] = f"{repaired}\n{step.get('detail') or ''}".strip()
    return step


# ---------------------------------------------------------------------------
# 当期活动导航兜底（上游已合入 dev-v2 但尚未发版 Release 时，只读拉原版 Stages/<前缀>.json）
# ---------------------------------------------------------------------------


def _official_resource_dirs(config: Config) -> list[Path]:
    """上游官方资源目录（热更新层在前，本体在后）；自定义 `maa_resource_dir` 时只看它。"""
    configured = config.get("maa_resource_dir")
    if configured is not None:
        return [Path(str(configured))]
    return [MAA_DATA_DIR / "MaaResource" / "resource", MAA_DATA_DIR / "resource"]


def _official_has_stage_nav(config: Config, prefix: str) -> bool:
    if not _STAGE_PREFIX_RE.fullmatch(prefix):
        return False
    return any(
        (res_dir / "tasks" / "Stages" / f"{prefix}.json").is_file()
        for res_dir in _official_resource_dirs(config)
    )


def _local_task_keys(resource_dirs: list[Path]) -> set[str]:
    keys: set[str] = set()
    for res_dir in resource_dirs:
        tasks_dir = res_dir / "tasks"
        if not tasks_dir.is_dir():
            continue
        for path in tasks_dir.rglob("*.json"):
            data = load_json(path, None)
            if isinstance(data, dict):
                keys.update(str(k) for k in data)
    return keys


def _local_templates(resource_dirs: list[Path]) -> set[str]:
    found: set[str] = set()
    for res_dir in resource_dirs:
        tpl_dir = res_dir / "template"
        if not tpl_dir.is_dir():
            continue
        for path in tpl_dir.rglob("*"):
            if path.is_file():
                found.add(path.name)
                found.add(path.relative_to(tpl_dir).as_posix())
    return found


def _iter_str_refs(value: Any) -> list[str]:
    if isinstance(value, str) and value.strip():
        return [value.strip()]
    if isinstance(value, list):
        return [item.strip() for item in value if isinstance(item, str) and item.strip()]
    return []


def _validate_stage_nav_task(
    prefix: str, key: Any, body: Any, known_keys: set[str], known_templates: set[str]
) -> str:
    if not isinstance(body, dict):
        return f"{prefix}.json 的 {key} 不是对象"
    base = body.get("baseTask")
    if isinstance(base, str) and base.strip() and base.strip() not in known_keys:
        return f"{prefix}.json 依赖本机缺失的 baseTask：{base.strip()}"
    for tpl in _iter_str_refs(body.get("template")):
        if tpl not in known_templates:
            return f"{prefix}.json 依赖本机缺失的模板：{tpl}"
    for field in ("next", "sub"):
        for ref in _iter_str_refs(body.get(field)):
            if not ref.startswith("#") and ref not in known_keys and ref.rsplit("@", 1)[-1] not in known_keys:
                return f"{prefix}.json 依赖本机缺失的任务：{ref}"
    return ""


def validate_stage_nav_payload(
    prefix: str, data: Any, resource_dirs: list[Path]
) -> str:
    """校验上游 `Stages/<prefix>.json` 结构及对本机官方资源的依赖。通过返回空串。"""
    if not _STAGE_PREFIX_RE.fullmatch(prefix):
        return f"非法活动前缀：{prefix!r}"
    if not isinstance(data, dict) or not data:
        return f"{prefix}.json 不是非空对象"
    anchor_re = re.compile(rf"^{re.escape(prefix)}-\d{{1,2}}$")
    has_anchor = any(
        anchor_re.fullmatch(str(key)) and isinstance(body, dict) and bool(body.get("next"))
        for key, body in data.items()
    )
    if not has_anchor:
        return f"{prefix}.json 里没有可用的 {prefix}-<数字> 锚点任务"
    known_keys = _local_task_keys(resource_dirs) | {str(k) for k in data}
    known_templates = _local_templates(resource_dirs)
    for key, body in data.items():
        err = _validate_stage_nav_task(prefix, key, body, known_keys, known_templates)
        if err:
            return err
    return ""


def _fetch_stage_nav_json(prefix: str) -> tuple[dict[str, Any] | None, str]:
    """从上游 `dev-v2` 拉取原版 `Stages/<prefix>.json`。404 视为尚未合入，返回 `(None, "")`。"""
    url = UPSTREAM_STAGE_NAV_URL.format(prefix=prefix)
    request = urllib.request.Request(url, headers={"User-Agent": "maa-remote"})
    try:
        with urllib.request.urlopen(request, timeout=UPSTREAM_STAGE_NAV_TIMEOUT) as response:
            raw = response.read(UPSTREAM_STAGE_NAV_MAX_BYTES + 1)
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return None, ""
        return None, f"拉取 {prefix}.json 失败：HTTP {exc.code}"
    except (urllib.error.URLError, OSError, TimeoutError, ValueError) as exc:
        return None, f"拉取 {prefix}.json 失败：{type(exc).__name__}: {exc}"
    if len(raw) > UPSTREAM_STAGE_NAV_MAX_BYTES:
        return None, f"{prefix}.json 超过大小上限"
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        return None, f"{prefix}.json 解析失败：{exc}"
    if not isinstance(parsed, dict):
        return None, f"{prefix}.json 顶层不是对象"
    return parsed, ""


def prune_stage_overlays(config: Config) -> list[str]:
    """官方资源已收录同名 `Stages/<prefix>.json` 时清理本地兜底缓存（自动退让）。"""
    if config.get("maa_resource_dir") is not None or not UPSTREAM_STAGE_OVERLAY_DIR.is_dir():
        return []
    pruned: list[str] = []
    for path in sorted(UPSTREAM_STAGE_OVERLAY_DIR.glob("*.json")):
        if _official_has_stage_nav(config, path.stem):
            path.unlink(missing_ok=True)
            pruned.append(path.stem)
    return pruned


def active_stage_overlays(config: Config) -> list[Path]:
    """当前生效的兜底 `Stages/<prefix>.json`（官方尚未包含，且非自定义 resource 目录）。"""
    if config.get("maa_resource_dir") is not None or not UPSTREAM_STAGE_OVERLAY_DIR.is_dir():
        return []
    return [
        path
        for path in sorted(UPSTREAM_STAGE_OVERLAY_DIR.glob("*.json"))
        if _STAGE_PREFIX_RE.fullmatch(path.stem) and not _official_has_stage_nav(config, path.stem)
    ]


def copy_active_stage_overlays(config: Config, target_resource_dir: Path) -> list[str]:
    """把当前生效的兜底 `Stages/*.json` 拷入临时 `resource/tasks/Stages/` 目录。"""
    overlays = active_stage_overlays(config)
    if not overlays:
        return []
    dst_dir = target_resource_dir / "tasks" / "Stages"
    dst_dir.mkdir(parents=True, exist_ok=True)
    for src in overlays:
        shutil.copy2(src, dst_dir / src.name)
    return [src.stem for src in overlays]


@contextmanager
def stage_overlay_config(
    config: Config, env: dict[str, str]
) -> Iterator[tuple[dict[str, str], list[str]]]:
    """有活跃兜底导航时构造临时 `MAA_CONFIG_DIR` 并返回 `["--user-resource"]`；否则原样透传。"""
    if not active_stage_overlays(config):
        yield env, []
        return
    source = Path(env["MAA_CONFIG_DIR"])
    with tempfile.TemporaryDirectory(prefix="maa-stage-overlay-") as raw:
        root = Path(raw)
        for name in ("profiles", "tasks", "resource"):
            if (source / name).is_dir():
                shutil.copytree(source / name, root / name)
        for name in ("cli.toml", "asst.toml"):
            if (source / name).is_file():
                shutil.copy2(source / name, root / name)
        copy_active_stage_overlays(config, root / "resource")
        yield {**env, "MAA_CONFIG_DIR": str(root)}, ["--user-resource"]


def sync_activity_stage_nav(config: Config, at: datetime | None = None) -> dict[str, Any]:
    """当期活动在官方资源缺 `Stages/<prefix>.json` 时，从上游 `dev-v2` 拉原版到隔离缓存。"""
    pruned = prune_stage_overlays(config)
    if config.get("maa_resource_dir") is not None:
        return {"ok": True, "changed": bool(pruned), "fetched": [], "pruned": pruned, "detail": ""}
    import maa_gamedata

    prefixes: list[str] = []
    for entry in maa_gamedata.open_activities(maa_gamedata.load_layout(), at):
        family = str(entry.get("family") or "").strip()
        if _STAGE_PREFIX_RE.fullmatch(family) and family not in prefixes:
            prefixes.append(family)
    fetched: list[str] = []
    notes: list[str] = []
    official_dirs = _official_resource_dirs(config)
    for prefix in prefixes:
        if _official_has_stage_nav(config, prefix):
            continue
        data, err = _fetch_stage_nav_json(prefix)
        if err:
            notes.append(err)
            continue
        if data is None:
            continue
        bad = validate_stage_nav_payload(prefix, data, official_dirs)
        if bad:
            notes.append(bad)
            continue
        if load_json(UPSTREAM_STAGE_OVERLAY_DIR / f"{prefix}.json", None) != data:
            atomic_write_json(UPSTREAM_STAGE_OVERLAY_DIR / f"{prefix}.json", data)
            fetched.append(prefix)
    return {
        "ok": not notes,
        "changed": bool(fetched or pruned),
        "fetched": fetched,
        "pruned": pruned,
        "detail": "；".join(notes),
    }


def _apply_stage_nav_sync(
    config: Config, started: datetime, result: dict[str, Any]
) -> None:
    """更新成功后顺带同步当期活动导航兜底；同步失败不拖垮主更新结果。"""
    sync = sync_activity_stage_nav(config, started)
    steps = result.get("steps")
    if isinstance(steps, dict):
        steps["stage_nav"] = {
            "ok": bool(sync["ok"]),
            "changed": bool(sync["changed"]),
            "fetched": list(sync["fetched"]),
            "pruned": list(sync["pruned"]),
            "detail": str(sync["detail"])[-300:],
        }
    parts: list[str] = []
    if sync["fetched"]:
        parts.append(f"已从上游 dev-v2 同步活动导航：{', '.join(sync['fetched'])}")
    if sync["pruned"]:
        parts.append(f"官方已收录，清理兜底导航：{', '.join(sync['pruned'])}")
    if sync["detail"]:
        parts.append(str(sync["detail"]))
    if parts:
        joined = "\n".join(parts)
        prev = str(result.get("detail") or "")
        result["detail"] = f"{prev}\n{joined}".strip()[-1000:]


# 不升级 maa-cli 时的占位结果（活动监控每小时那一趟、开跑前自愈只动 MaaCore + 资源）。
CLI_SKIPPED: dict[str, Any] = {"ok": True, "changed": False, "detail": ""}


def _versions_changed(cli_step: Mapping[str, Any], cli_before: str, cli_after: str, core_changed: bool) -> bool:
    return (
        bool(cli_step.get("changed"))
        or (bool(cli_before) and bool(cli_after) and cli_before != cli_after)
        or core_changed
    )


def _update_steps(config: Config, *, include_cli: bool = True) -> dict[str, Any]:
    cli_before, core_before = read_maa_versions(config)
    head_before = resource_head()
    cli_step = upgrade_maa_cli(config) if include_cli else dict(CLI_SKIPPED)
    core_step = update_maa_core(config)
    # The hot-update directory overrides files bundled with MaaCore. Updating
    # only MaaCore can therefore leave an older infrast.json pointing at
    # templates that no longer exist in the new bundle. Do not advance the
    # overlay when the core update itself failed, because the inverse mismatch
    # (new resources on an old core) is unsafe too.
    hot_step = (
        update_hot_resources(config)
        if core_step.get("ok")
        else {"ok": False, "detail": "MaaCore 更新失败，未更新热更新资源"}
    )
    cli_after, core_after = read_maa_versions(config)
    cli_after = cli_after or cli_before
    core_after = core_after or core_before
    persist_installed_versions(config, cli_after, core_after)
    ok = bool(cli_step.get("ok")) and bool(core_step.get("ok")) and bool(hot_step.get("ok"))
    core_changed = bool(core_before) and bool(core_after) and core_before != core_after
    changed = _versions_changed(cli_step, cli_before, cli_after, core_changed)
    detail = "\n".join(
        str(part)
        for part in (cli_step.get("detail"), core_step.get("detail"), hot_step.get("detail"))
        if part
    )
    if not ok and not detail:
        detail = "上游更新失败"
    head_after = resource_head()
    return {
        "ok": ok,
        "status": "ok" if ok else "failed",
        "changed": changed,
        "core_changed": core_changed,
        "hot_ok": bool(hot_step.get("ok")),
        "steps": {
            "cli": {key: cli_step.get(key) for key in ("ok", "changed", "detail")},
            "core": {"ok": bool(core_step.get("ok")), "changed": core_changed,
                     "detail": str(core_step.get("detail") or "")[-500:]},
            "hot": {"ok": bool(hot_step.get("ok")),
                    "changed": bool(head_before) and head_before != head_after,
                    "detail": str(hot_step.get("detail") or "")[-500:]},
        },
        "cli_before": cli_before,
        "cli_after": cli_after,
        "core_before": core_before,
        "core_after": core_after,
        "resource_head_before": head_before,
        "resource_head_after": head_after,
        "detail": detail[-1000:],
    }


def _run_locked(
    config: Config, source: str, started: datetime, previous: Mapping[str, Any],
    *, include_cli: bool = True,
) -> dict[str, Any]:
    """调用方已持 `run.lock`：跑更新、写 `upstream.json` 和 `last_run.json`。"""
    base = {
        "source": source,
        "pid": os.getpid(),
        "started_at": started.isoformat(),
        "last_success_at": previous.get("last_success_at") or "",
    }
    _write_upstream({**base, "state": "running"})
    result = _update_steps(config, include_cli=include_cli)
    if result["ok"]:
        _apply_stage_nav_sync(config, started, result)
    finished = now_beijing()
    result["summary"] = format_update_summary(result)
    _write_upstream({
        **base,
        **result,
        "state": "done",
        "finished_at": finished.isoformat(),
        "last_success_at": finished.isoformat() if result["ok"] else base["last_success_at"],
    })
    merge_last_run({
        "resource_update_attempted_at": started.isoformat(),
        "resource_update_status": result["status"],
        "resource_update_detail": result["detail"],
        "resource_update_summary": result["summary"],
        "resource_update_changed": result["changed"],
        "maa_cli_version": result["cli_after"],
        "maa_core_version": result["core_after"],
    })
    return result


def run_update(
    config: Config, source: str, at: datetime | None = None, *, include_cli: bool = True
) -> dict[str, Any]:
    """持 `run.lock` 跑完更新（`include_cli=False` 时不动 maa-cli），写 `upstream.json` 和
    `last_run.json`；不发 Discord。

    抢不到锁就跳过（`status == "skipped"`），不算失败。
    """
    started = at or now_beijing()
    previous = load_upstream()
    with run_lock(blocking=False, holder="update", detail=SOURCE_LABELS.get(source, source)) as acquired:
        if not acquired:
            who = lock_holder_text(run_lock_holder()) or "另一场"
            result: dict[str, Any] = {
                "ok": False,
                "status": "skipped",
                "changed": False,
                "detail": f"跳过：{who}正在用 maa-cli",
                "summary": f"今天跳过了上游更新：{who}正在用 maa-cli",
            }
            # 只记一笔 last_skip：不改 state，免得盖住上一次「不自洽」的记录。
            _write_upstream({**previous, "last_skip": {
                "at": started.isoformat(), "source": source, "detail": result["detail"]}})
            merge_last_run({
                "resource_update_attempted_at": started.isoformat(),
                "resource_update_status": "skipped",
                "resource_update_detail": result["detail"],
                "resource_update_summary": result["summary"],
                "resource_update_changed": False,
            })
            return result
        return _run_locked(config, source, started, previous, include_cli=include_cli)


def heal_interrupted_update(config: Config) -> str:
    """开跑前（调用方**已持** `run.lock`）：MaaResource 有 git 残局先恢复；上次上游更新
    断在半路（`inconsistency()`）就重跑一次 MaaCore + 资源更新。返回做了什么（没事是空串）。

    更新次数变多（活动监控每小时那一趟）以后，断在半路的机会也变多；原来一断就要人手动
    处理，后面的早晚场全被 `hard_block()` 拦下。修不好时 `hard_block()` 照旧拦、照旧告警。
    """
    if not is_live_home():
        return ""
    notes = [repair_resource_repo()]
    previous = load_upstream()
    if inconsistency(previous):
        result = _run_locked(config, "self_heal", now_beijing(), previous, include_cli=False)
        notes.append("上次上游更新断在半路，已重新更新" + ("" if result.get("ok") else "（仍未成功）"))
    return "；".join(note for note in notes if note)


# ---------------------------------------------------------------------------
# 状态（Wado's MAA 用）
# ---------------------------------------------------------------------------


def online_signals(config: Config) -> dict[str, Any]:
    """联网查「上游有新版」（V2 / V7'）：带代理，总预算 < 20 秒。只显示，不动手。"""
    result: dict[str, Any] = {"maa_cli_latest": "", "maa_resource_remote_head": "", "errors": []}
    env = _brew_env(config, auto_update=False)
    brew = _brew(env)
    if brew:
        code, stdout, stderr = _run_captured(
            [brew, "info", "--json=v2", _formula(config)], env=env, timeout=8
        )
        try:
            stable = json.loads(stdout)["formulae"][0]["versions"]["stable"]
            result["maa_cli_latest"] = f"v{str(stable).lstrip('v')}"
        except (ValueError, KeyError, IndexError, TypeError):
            result["errors"].append(f"brew info 失败：{_combined_output(stdout, stderr)[-200:] or code}")
    code, stdout, stderr = _run_captured(
        ["git", "ls-remote", MAA_RESOURCE_REMOTE, "refs/heads/main"],
        env=maa_subprocess_env(config, keep_proxy=True),
        timeout=10,
    )
    head = stdout.split()[0] if stdout.split() else ""
    if code == 0 and _SHA_RE.match(head):
        result["maa_resource_remote_head"] = head
    else:
        result["errors"].append(f"git ls-remote 失败：{_combined_output(stdout, stderr)[-200:] or code}")
    return result


def status(config: Config, *, online: bool = False, at: datetime | None = None) -> dict[str, Any]:
    """`upstream status` 的数据：spike §6(b) 的判定 + §5 的信号。默认离线、只读。"""
    now = at or now_beijing()
    record = load_upstream()
    holder = run_lock_holder()
    running = bool(holder and holder.get("holder") == "update")
    start = game_day_start(now)
    try:
        last_success = datetime.fromisoformat(str(record.get("last_success_at") or ""))
    except ValueError:
        last_success = None
    fresh = bool(last_success and last_success >= start)
    problems = pinned_problems(config)
    unsettled = inconsistency(record, update_running=running)
    cli, core = read_maa_versions(config)
    manifest = MAA_CACHE_DIR / "core-manifest-beta.json"
    data: dict[str, Any] = {
        "schema_version": UPSTREAM_SCHEMA_VERSION,
        "checked_at": now.isoformat(),
        "running": running,
        "lock": {
            "held": holder is not None or running,
            "holder": holder or {},
            "text": lock_holder_text(holder),
        },
        "pinned": {"ok": not problems, "problems": problems},
        "consistent": {"ok": not unsettled, "reason": unsettled},
        "fresh": fresh,
        "game_day_start": start.isoformat(),
        "last_success_at": record.get("last_success_at") or "",
        "last": record,
        "versions": {
            "maa_cli": cli,
            "maa_core": core,
            "maa_core_recorded": str(config.get("maa_core_version") or ""),
            "resource_last_updated": _json_field(MAA_DATA_DIR / "resource" / "version.json", "last_updated"),
            "maa_resource_head": resource_head(),
            "beta_core_latest": _json_field(manifest, "version"),
            "beta_core_checked_at": _mtime(manifest),
        },
        "update_blocked": update_gate(config, now) or (
            "上游更新正在跑" if running else ""
        ),
    }
    blocked = (
        "maa-cli 的更新源被改了：" + "；".join(problems) if problems else unsettled
    )
    data["block_reason"] = blocked
    if running:
        data["verdict"] = "running"
    elif blocked:
        data["verdict"] = "blocked"
    elif not fresh:
        data["verdict"] = "stale"
    else:
        data["verdict"] = "ok"
    if online:
        signals = online_signals(config)
        signals["maa_cli_outdated"] = bool(signals["maa_cli_latest"] and cli
                                           and signals["maa_cli_latest"] != cli)
        signals["maa_resource_outdated"] = bool(
            signals["maa_resource_remote_head"]
            and data["versions"]["maa_resource_head"]
            and signals["maa_resource_remote_head"] != data["versions"]["maa_resource_head"]
        )
        data["online"] = signals
    return data


def status_text(data: Mapping[str, Any]) -> str:
    verdict = data.get("verdict")
    versions = data.get("versions") or {}
    tail = f"maa-cli {versions.get('maa_cli') or '未知'} · MaaCore {versions.get('maa_core') or '未知'}"
    if verdict == "running":
        return f"⏳ 上游更新正在跑（{tail}）"
    if verdict == "blocked":
        return f"⛔ {data.get('block_reason')}（{tail}）"
    if verdict == "stale":
        return f"🕓 本游戏日还没成功更新过（{tail}）"
    return f"✅ 上游一致、今天已更新（{tail}）"


def main(argv: list[str]) -> int:
    if len(argv) == 3 and argv[1] == "update" and argv[2] in SOURCE_LABELS:
        config = load_config()
        source = argv[2]
        if source != "plan_card":
            reason = update_gate(config)
            if reason:
                previous = load_upstream()
                _write_upstream({**previous, "last_skip": {
                    "at": now_beijing().isoformat(), "source": source, "detail": reason}})
                print(reason, file=sys.stderr)
                return 1
        result = run_update(config, source)
        print(result.get("summary") or result.get("detail") or "")
        return 0 if result.get("status") != "failed" else 1
    print("用法：maa_upstream.py update <plan_card|gui|manual>", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
