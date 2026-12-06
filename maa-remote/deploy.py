#!/usr/bin/env python3
"""Idempotently deploy Wado's MAA into its standalone home (~/.wados-maa)."""

from __future__ import annotations

import argparse
import json
import os
import plistlib
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, cast


ROOT = Path(__file__).resolve().parent
USER_HOME = Path.home()
HERMES_HOME = USER_HOME / ".wados-maa"
MAA_CONFIG_HOME = USER_HOME / ".config" / "maa-cli"
CHANNEL_PLACEHOLDER = "REPLACE_WITH_DISCORD_CHANNEL_ID"
changed: list[str] = []
BACKUP_STAMP = datetime.now().strftime("%Y%m%dT%H%M%S")
backed_up: set[Path] = set()


def backup_root() -> Path:
    """本次部署的备份目录。调用时才按 `HERMES_HOME` 算，单测 patch 后不会写进线上目录。"""
    return HERMES_HOME / "backups" / "maa-setup" / BACKUP_STAMP


def ensure_dir(path: Path, mode: int = 0o700) -> None:
    path.mkdir(parents=True, exist_ok=True)
    os.chmod(path, mode)


def backup(path: Path) -> None:
    if not path.exists() or path in backed_up:
        return
    relative = Path(str(path).lstrip("/"))
    target = backup_root() / relative
    ensure_dir(target.parent)
    shutil.copy2(path, target)
    os.chmod(target, 0o600)
    backed_up.add(path)


def write_bytes(path: Path, data: bytes, mode: int = 0o600) -> None:
    if path.exists() and path.read_bytes() == data:
        return
    backup(path)
    ensure_dir(path.parent)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp_name, mode)
        os.replace(tmp_name, path)
        os.chmod(path, mode)
    finally:
        try:
            os.unlink(tmp_name)
        except FileNotFoundError:
            pass
    changed.append(str(path))


def write_text(path: Path, value: str, mode: int = 0o600) -> None:
    write_bytes(path, value.encode("utf-8"), mode)


def copy_file(source: Path, target: Path, mode: int) -> None:
    write_bytes(target, source.read_bytes(), mode)


# Keys in `state/config.json` that live processes probe and rewrite. They are
# runtime caches, not configuration the repository owns, so a seed value is only
# a first-boot fallback: once the host has its own value, the seed must never
# clobber it (`deploy_state()`).
#   maa_core_version / maa_cli_version — written by the plan card's version probe
#   activity_stages                    — written by the activity watcher / plan card
# **Adding a key of this kind? Add it here too** — DEV_GUIDE §8 不变量 #25, and
# `test_every_known_runtime_cache_key_is_preserved_on_deploy` will fail until
# you do.
PRESERVED_RUNTIME_CACHE_KEYS = (
    "maa_core_version",
    "maa_cli_version",
    "activity_stages",
)

# 已经没有代码再读的配置键。`deploy_state()` 每次部署顺手删掉它们——
# config.json 是逐键 merge 的，不删就会永远留在线上（只删键不升 schema_version）。
RETIRED_CONFIG_KEYS = (
    # 肉鸽整套移除（K16）。
    "roguelike_run_timeout",
    "clearing_enabled",
    "clearing_manual_after_days",
    "clearing_annihilation_sanity",
    "clearing_ex_stage_count",
    "clearing_sanity_ocr_roi",
    # 模拟器 → PlayCover：设备层换成 `maa_playcover.py`，这些模拟器 / ADB 键没人读了。
    "emulator_app",
    "emulator_bundle_id",
    "emulator_process_ignore_case",
    "adb_path",
    "adb_address",
    "game_package",
    "emulator_boot_timeout",
    "emulator_settle_timeout",
    "emulator_settle_quiet_seconds",
    "emulator_settle_slow_seconds",
    "quit_grace_seconds",
    "emulator_probe_timeout",
)

MAA_CONFIG_RELATIVE_PATHS = (
    Path("profiles/default.toml"),
    Path("tasks/daily.toml"),
    Path("tasks/depot.toml"),
    # 练度后备：森空岛不可用时由 `maa_depot.run_depot()` 在同一次会话里跑 `maa run operbox`。
    Path("tasks/operbox.toml"),
    Path("tasks/infrast-smoke.toml"),
    Path("cli.toml"),
    Path("resource/tasks/tasks.json"),
    # 三丽鸥联动界面主题的主页入口模板，由 tasks.json 里的 `<入口>Sanrio` 引用。
    *(
        Path("resource/template/UiTheme/Sanrio") / name
        for name in (
            "Friends.png",
            "Mall.png",
            "Task.png",
            "Terminal.png",
            "Recruit.png",
            "EnterInfrast.png",
            "DepotEnter.png",
            "OperBoxEnter.png",
            "GachaEnter.png",
        )
    ),
)

# `maa_daily.render_daily_toml()` rewrites `tasks/daily.toml` before every run,
# so `--check` checks existence only for it, while comparing all other configs
# (especially `resource/tasks/tasks.json`) byte for byte.
RUNTIME_REWRITTEN_MAA_CONFIGS = frozenset({Path("tasks/daily.toml")})


def maa_config_file_pairs() -> list[tuple[Path, Path]]:
    """Return every repository-managed maa-cli config and its runtime target."""
    source_root = ROOT / "config" / "maa-cli"
    return [
        (source_root / path, MAA_CONFIG_HOME / path)
        for path in MAA_CONFIG_RELATIVE_PATHS
    ]


def maa_config_content_checked_pairs() -> list[tuple[Path, Path]]:
    """The subset of `maa_config_file_pairs()` whose bytes must match the repo."""
    source_root = ROOT / "config" / "maa-cli"
    return [
        (source_root / path, MAA_CONFIG_HOME / path)
        for path in MAA_CONFIG_RELATIVE_PATHS
        if path not in RUNTIME_REWRITTEN_MAA_CONFIGS
    ]


def content_mismatches(file_pairs: list[tuple[Path, Path]]) -> list[str]:
    """Report deployed files whose bytes differ; missing targets are reported separately."""
    return [
        str(target)
        for source, target in file_pairs
        if target.is_file() and target.read_bytes() != source.read_bytes()
    ]


def load_json(path: Path, default: Any) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default


def write_json(path: Path, value: Any) -> None:
    write_text(path, json.dumps(value, ensure_ascii=False, indent=2) + "\n")


# 部署到 `$WADOS_MAA_HOME/scripts/` 的 Python 脚本，`deploy_scripts()` 和 `--check` 共用。
# 必须与仓库 `scripts/*.py` 一一对应（`test_script_names_match_the_repository_scripts`）。
SCRIPT_NAMES = (
    "maa_common.py",
    "maa_playcover.py",
    "maa_plan_card.py",
    "maa_activity_watch.py",
    "maa_depot.py",
    "maa_daily.py",
    "maa_action.py",
    "maa_clearing.py",
    "maa_copilot.py",
    "maa_farming.py",
    "maa_gamedata.py",
    "maa_copilot_worker.py",
    "maa_skland.py",
    "maa_schedule.py",
    "maa_settings.py",
    "maa_upstream.py",
    "maa_notify.py",
    "maa_tls.py",
    "maa_api.py",
    "maa_daemon.py",
    "maa_ios_resign.py",
)
# swiftc 编译产物：线上是二进制，`--check` 只查存在。
COMPILED_HELPERS = ("ocrbox", "winmove", "barkcrypt")
LAUNCHER_NAME = "wados-maa-launcher"
LAUNCHER_IDENTIFIER = "io.github.ffkiyo7.wados-maa.launcher"
LAUNCHER_SIGN_IDENTITY = "Apple Development"


def script_file_pairs() -> list[tuple[Path, Path]]:
    target = HERMES_HOME / "scripts"
    return [(ROOT / "scripts" / name, target / name) for name in SCRIPT_NAMES]


def deploy_scripts() -> None:
    ensure_dir(HERMES_HOME / "scripts", 0o700)
    for source, target in script_file_pairs():
        copy_file(source, target, 0o700)


def deploy_skland_token() -> None:
    """SKLAND_HG_TOKEN env -> copilot/hg_token.txt (0600); missing is fine."""
    token = os.environ.get("SKLAND_HG_TOKEN", "").strip()
    if not token:
        return
    target = HERMES_HOME / "state" / "maa" / "copilot" / "hg_token.txt"
    write_text(target, token + "\n", 0o600)


def deploy_ocrbox() -> None:
    """Compile the Vision-based OCR helper (macOS) into `$WADOS_MAA_HOME/scripts/`."""
    _compile_swift(
        "ocrbox",
        "接管弹窗 watchdog 将不可用，代理指挥开着的关卡会全部失败！",
    )


def deploy_winmove() -> None:
    """Compile the window mover `maa_playcover.settle_game_window()` uses."""
    _compile_swift(
        "winmove",
        "游戏窗口开在别的屏上时挪不回 MAA-Game，台前调度一挤它就截不到图！",
    )


def deploy_barkcrypt() -> None:
    """Compile the AES-GCM Bark encryption helper (`barkcrypt.swift`)."""
    _compile_swift(
        "barkcrypt",
        "Bark 端到端加密推送将不可用（通知自动降级不阻断跑场）。",
    )


def deploy_launcher(target_home: Path | None = None) -> None:
    """编译并以固定身份签名 S0-4 方案 B Swift launcher (`wados-maa-launcher`)。"""
    home = target_home or HERMES_HOME
    source = ROOT / "daemon" / f"{LAUNCHER_NAME}.swift"
    target = home / "scripts" / LAUNCHER_NAME
    if not source.is_file() or shutil.which("swiftc") is None:
        return
    needs_build = not target.is_file() or target.stat().st_mtime < source.stat().st_mtime
    if needs_build:
        ensure_dir(target.parent, 0o700)
        try:
            result = subprocess.run(
                ["swiftc", "-O", str(source), "-o", str(target)],
                capture_output=True,
                text=True,
                check=False,
                timeout=180,
            )
            if result.returncode != 0:
                raise RuntimeError(result.stderr[-500:])
            os.chmod(target, 0o700)
            changed.append(str(target))
        except (OSError, subprocess.SubprocessError, RuntimeError) as exc:
            print(
                f"{LAUNCHER_NAME} 编译失败（{type(exc).__name__}: {exc}）——守护进程将缺少固定签名入口。",
                file=sys.stderr,
            )
            return
    if shutil.which("codesign"):
        identity = os.environ.get("WADOS_LAUNCHER_SIGN_IDENTITY", LAUNCHER_SIGN_IDENTITY).strip()
        if identity:
            sign = subprocess.run(
                [
                    "codesign",
                    "--force",
                    "--sign",
                    identity,
                    "--identifier",
                    LAUNCHER_IDENTIFIER,
                    str(target),
                ],
                capture_output=True,
                text=True,
                check=False,
                timeout=30,
            )
            if sign.returncode != 0:
                print(
                    f"{LAUNCHER_NAME} 签名跳过（{sign.stderr.strip()[-200:]}）",
                    file=sys.stderr,
                )


def is_standalone_mode(explicit: bool = False) -> bool:
    """是否走独立模式：显式 `--standalone`，或仅设置了 `WADOS_MAA_HOME`（未设 `HERMES_HOME`）。"""
    if explicit:
        return True
    wados = os.environ.get("WADOS_MAA_HOME", "").strip()
    hermes = os.environ.get("HERMES_HOME", "").strip()
    return bool(wados) and not hermes


def resolve_standalone_home(explicit_home: str = "") -> Path:
    raw = explicit_home.strip() or os.environ.get("WADOS_MAA_HOME", "").strip()
    return Path(raw).expanduser() if raw else USER_HOME / ".wados-maa"


def deploy_daemon_files(target_home: Path) -> None:
    """独立模式初始化 `daemon/daemon.json` 与 LaunchAgent plist 模板渲染（不碰 ~/Library/LaunchAgents）。"""
    daemon_dir = target_home / "daemon"
    logs_dir = target_home / "logs"
    ensure_dir(daemon_dir, 0o700)
    ensure_dir(logs_dir, 0o700)

    cfg_path = daemon_dir / "daemon.json"
    if not cfg_path.exists():
        write_json(
            cfg_path,
            {
                "schema_version": 1,
                "notify_backend": "none",
                "bark_base_url": "https://api.day.app",
                "bark_icon_url": "",
                "depot_enabled": False,
            },
        )

    plist_src = ROOT / "daemon" / "io.github.ffkiyo7.wados-maa.daemon.plist"
    if plist_src.is_file():
        config = load_json(target_home / "state" / "maa" / "config.json", {})
        proxy = str(config.get("upstream_proxy") or "http://127.0.0.1:7890") if isinstance(config, dict) else "http://127.0.0.1:7890"
        rendered = (
            plist_src.read_text(encoding="utf-8")
            .replace("__SCRIPTS_DIR__", str(target_home / "scripts"))
            .replace("__PYTHON_BIN__", sys.executable)
            .replace("__WADOS_MAA_HOME__", str(target_home))
            .replace("__LOGS_DIR__", str(logs_dir))
            .replace("__UPSTREAM_PROXY__", proxy)
        )
        write_text(daemon_dir / plist_src.name, rendered, 0o600)

    rescue_src = ROOT / "daemon" / "rescue.html"
    if rescue_src.is_file():
        copy_file(rescue_src, daemon_dir / "rescue.html", 0o600)

    icon_src = ROOT / "daemon" / "icon.png"
    if icon_src.is_file():
        copy_file(icon_src, daemon_dir / "icon.png", 0o600)

    cf_tmpl = ROOT / "daemon" / "wados-maa-cloudflared.yml.tmpl"
    cf_yml = daemon_dir / "wados-maa-cloudflared.yml"
    if cf_tmpl.is_file():
        dcfg = load_json(cfg_path, {})
        api_port = int(dcfg.get("api_port") or 18170) if isinstance(dcfg, dict) else 18170
        remote_url = str(dcfg.get("remote_url") or "https://maa.luxraykit.com") if isinstance(dcfg, dict) else "https://maa.luxraykit.com"
        hostname = remote_url.replace("https://", "").replace("http://", "").split("/", 1)[0] or "maa.luxraykit.com"
        tunnel_id = "dcd1aac1-ff11-4a1f-b91c-9fb37b045716"
        creds = USER_HOME / ".cloudflared" / f"{tunnel_id}.json"
        rendered_yml = (
            cf_tmpl.read_text(encoding="utf-8")
            .replace("__TUNNEL_ID__", tunnel_id)
            .replace("__CREDENTIALS_FILE__", str(creds))
            .replace("__HOSTNAME__", hostname)
            .replace("__API_PORT__", str(api_port))
            .replace("__TLS_CERT_PATH__", str(daemon_dir / "tls" / "cert.pem"))
        )
        write_text(cf_yml, rendered_yml, 0o600)

    cf_plist_src = ROOT / "daemon" / "io.github.ffkiyo7.wados-maa.cloudflared.plist"
    if cf_plist_src.is_file():
        rendered_cf_plist = (
            cf_plist_src.read_text(encoding="utf-8")
            .replace("__CLOUDFLARED_CONFIG__", str(cf_yml))
            .replace("__LOGS_DIR__", str(logs_dir))
        )
        write_text(daemon_dir / cf_plist_src.name, rendered_cf_plist, 0o600)


# 最后一次真机跑通时的组件版本（DEV_GUIDE §7.1）。`--check` 只报告漂移，不影响 `ok`。
VERIFIED_VERSIONS_PATH = ROOT / "config" / "verified_versions.json"
VERIFIED_VERSIONS_SCHEMA = 1
PLAYCOVER_APP = Path("/Applications/PlayCover.app")
BETTERDISPLAY_APP = Path("/Applications/BetterDisplay.app")
ARKNIGHTS_APP_RELATIVE_PATH = (
    Path("Library") / "Containers" / "io.playcover.PlayCover" / "Applications"
    / "com.hypergryph.arknights.app"
)
# `--check` 比对的组件，顺序即输出顺序。MaaTools 的 VERN 要游戏在跑才读得到，只记录不比对。
CHECKED_COMPONENTS = ("maa-cli", "MaaCore", "PlayCover", "BetterDisplay", "Arknights")


def load_verified_versions(path: Path | None = None) -> dict[str, str]:
    """`{组件: 记录的版本}`；文件缺失、格式或 schema 不对抛 RuntimeError。"""
    path = VERIFIED_VERSIONS_PATH if path is None else path
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        raise RuntimeError(f"{path} 读不出：{type(exc).__name__}: {exc}") from exc
    if not isinstance(document, dict) or document.get("schema_version") != VERIFIED_VERSIONS_SCHEMA:
        raise RuntimeError(f"{path} 的 schema_version 不是 {VERIFIED_VERSIONS_SCHEMA}")
    components = document.get("components")
    if not isinstance(components, dict):
        raise RuntimeError(f"{path} 里没有 components 对象")
    verified: dict[str, str] = {}
    for name, entry in components.items():
        if isinstance(entry, dict) and isinstance(entry.get("version"), str):
            verified[name] = entry["version"]
    return verified


def bundle_short_version(app: Path) -> str:
    """`<app>/Contents/Info.plist`（iOS 包没有 Contents 层）的 `CFBundleShortVersionString`。"""
    candidates = [app / "Contents" / "Info.plist", app / "Info.plist"]
    plist = next((path for path in candidates if path.is_file()), None)
    if plist is None:
        raise RuntimeError(f"{app} 下没有 Info.plist")
    try:
        with plist.open("rb") as handle:
            document = plistlib.load(handle)
    except (OSError, plistlib.InvalidFileException, ValueError) as exc:
        raise RuntimeError(f"{plist} 读不出：{type(exc).__name__}: {exc}") from exc
    version = document.get("CFBundleShortVersionString") if isinstance(document, dict) else None
    if not isinstance(version, str) or not version.strip():
        raise RuntimeError(f"{plist} 里没有 CFBundleShortVersionString")
    return version.strip()


def probe_maa_versions(target_home: Path | None = None) -> tuple[str, str]:
    """`(maa-cli, MaaCore)`，取不到的为空串。复用 `maa_upstream` 的 `maa version` 解析，避免两套。"""
    scripts = str(ROOT / "scripts")
    if scripts not in sys.path:
        sys.path.insert(0, scripts)
    import maa_upstream

    home = target_home or HERMES_HOME
    config = load_json(home / "state" / "maa" / "config.json", {})
    # deploy 不 import maa_common；config.json 的形状由 read_maa_versions() 自己 .get() 兜底。
    return maa_upstream.read_maa_versions(cast(Any, config) if isinstance(config, dict) else {})


def installed_versions(target_home: Path | None = None) -> tuple[dict[str, str | None], dict[str, str]]:
    """`({组件: 版本或 None}, {组件: 取不到的原因})`。各探测失败互不影响，不抛。"""
    installed: dict[str, str | None] = {name: None for name in CHECKED_COMPONENTS}
    errors: dict[str, str] = {}
    try:
        cli, core = probe_maa_versions(target_home)
    except Exception as exc:  # noqa: BLE001 — (c) 探测失败只记原因，--check 不能因为某个组件探测出错就整个崩掉
        errors["maa-cli"] = errors["MaaCore"] = f"{type(exc).__name__}: {exc}"
    else:
        for name, value in (("maa-cli", cli), ("MaaCore", core)):
            if value:
                installed[name] = value
            else:
                errors[name] = "maa version 没有输出这一项"
    probes = {
        "PlayCover": lambda: bundle_short_version(PLAYCOVER_APP),
        "BetterDisplay": lambda: bundle_short_version(BETTERDISPLAY_APP),
        "Arknights": lambda: bundle_short_version(USER_HOME / ARKNIGHTS_APP_RELATIVE_PATH),
    }
    for name, probe in probes.items():
        try:
            installed[name] = probe()
        except RuntimeError as exc:
            errors[name] = str(exc)
    return installed, errors


def check_versions(target_home: Path | None = None) -> tuple[dict[str, dict[str, Any]], list[str]]:
    """`({组件: {installed, verified, match}}, warnings)`。漂移、取不到都只进 warnings。"""
    warnings: list[str] = []
    try:
        verified = load_verified_versions()
    except RuntimeError as exc:
        verified = {}
        warnings.append(f"真机验证版本记录不可用：{exc}")
    installed, errors = installed_versions(target_home)
    report: dict[str, dict[str, Any]] = {}
    drifted: list[str] = []
    for name in CHECKED_COMPONENTS:
        have = installed.get(name)
        want = verified.get(name)
        match = None if have is None or want is None else have == want
        report[name] = {"installed": have, "verified": want, "match": match}
        if have is None:
            warnings.append(f"{name} 版本取不到：{errors.get(name, '未知原因')}")
        elif want is None and verified:
            warnings.append(f"{name} 在 {VERIFIED_VERSIONS_PATH.name} 里没有记录")
        elif match is False:
            drifted.append(f"{name} {want} → {have}")
    if drifted:
        warnings.append(
            "组件版本与最后一次真机验证不同（"
            + "；".join(drifted)
            + "）：跑通一次真机后按 DEV_GUIDE §7.1 更新 config/verified_versions.json"
        )
    return report, warnings


def check_standalone(target_home: Path) -> dict[str, Any]:
    """独立模式 `--check`（只读）：核对脚本、编译产物、maa-cli 配置、daemon 产物与组件版本漂移。"""
    script_pairs = [(ROOT / "scripts" / name, target_home / "scripts" / name) for name in SCRIPT_NAMES]
    exists_checked = [target for _source, target in script_pairs]
    exists_checked.extend(target_home / "scripts" / name for name in (*COMPILED_HELPERS, LAUNCHER_NAME))
    exists_checked.extend(target for _source, target in maa_config_file_pairs())
    exists_checked.extend(
        [
            target_home / "daemon" / "daemon.json",
            target_home / "daemon" / "rescue.html",
            target_home / "daemon" / "icon.png",
            target_home / "daemon" / "wados-maa-cloudflared.yml",
            target_home / "daemon" / "io.github.ffkiyo7.wados-maa.cloudflared.plist",
        ]
    )
    missing = [str(path) for path in exists_checked if not path.is_file()]
    content_pairs = [
        *script_pairs,
        *maa_config_content_checked_pairs(),
        (ROOT / "daemon" / "rescue.html", target_home / "daemon" / "rescue.html"),
        (ROOT / "daemon" / "icon.png", target_home / "daemon" / "icon.png"),
    ]
    mismatched = content_mismatches(content_pairs)
    versions, warnings = check_versions(target_home)
    ok = not missing and not mismatched
    return {
        "ok": ok,
        "mode": "standalone",
        "home": str(target_home),
        "missing": missing,
        "mismatched": mismatched,
        "versions": versions,
        "warnings": warnings,
    }


def deploy_standalone(target_home: Path) -> dict[str, Any]:
    """独立模式部署到 `target_home`（绝不触碰 `~/.hermes` 的任何文件）。"""
    global HERMES_HOME
    previous_home = HERMES_HOME
    HERMES_HOME = target_home
    try:
        deploy_scripts()
        existing = load_json(target_home / "state" / "maa" / "config.json", {})
        existing_channel = str(existing.get("channel_id") or "") if isinstance(existing, dict) else ""
        channel_id = os.environ.get("MAA_CHANNEL_ID", "").strip() or existing_channel
        if channel_id == CHANNEL_PLACEHOLDER:
            channel_id = ""
        deploy_state(channel_id)
        deploy_maa_config()
        deploy_skland_token()
        deploy_ocrbox()
        deploy_winmove()
        deploy_barkcrypt()
        deploy_launcher(target_home)
        deploy_daemon_files(target_home)
        return {
            "ok": True,
            "mode": "standalone",
            "home": str(target_home),
            "changed": list(changed),
            "backup": str(backup_root()),
        }
    finally:
        HERMES_HOME = previous_home


def _compile_swift(name: str, consequence: str) -> None:
    source = ROOT / "scripts" / f"{name}.swift"
    target = HERMES_HOME / "scripts" / name
    if not source.is_file() or shutil.which("swiftc") is None:
        return
    if target.is_file() and target.stat().st_mtime >= source.stat().st_mtime:
        return
    try:
        result = subprocess.run(
            ["swiftc", "-O", str(source), "-o", str(target)],
            capture_output=True,
            text=True,
            check=False,
            timeout=180,
        )
        if result.returncode != 0:
            raise RuntimeError(result.stderr[-500:])
        os.chmod(target, 0o700)
        changed.append(str(target))
    except (OSError, subprocess.SubprocessError, RuntimeError) as exc:
        print(
            f"{name} 编译失败（{type(exc).__name__}: {exc}）——{consequence}",
            file=sys.stderr,
        )


# `config.json` 的格式迁移（DEV_GUIDE §6.1）。版本号随种子 `state/config.json`
# 的 `schema_version` 走；`deploy_state()` 在 merge 种子**之前**把线上那份逐级升到
# 种子的版本。键是起点版本 N，函数吃 vN 吐 vN+1（`schema_version` 由
# `migrate_live_config()` 改写）。
CONFIG_MIGRATIONS: dict[int, Callable[[dict[str, Any]], dict[str, Any]]] = {}


def migrate_live_config(current: dict[str, Any], target_version: Any) -> dict[str, Any]:
    """把线上 config.json 升到种子的 `schema_version`；线上更新 / 不合法就拒绝部署。"""
    if type(target_version) is not int or target_version < 1:
        raise RuntimeError(f"仓库种子 config.json 的 schema_version 不合法：{target_version!r}")
    version = current.get("schema_version", 1)
    if type(version) is not int or version < 1 or version > target_version:
        raise RuntimeError(
            f"线上 config.json 的 schema_version={version!r} 比仓库种子（{target_version}）新或不合法："
            "多半是拿旧提交部署，先切回新提交再部署"
        )
    while version < target_version:
        step = CONFIG_MIGRATIONS.get(version)
        if step is None:
            raise RuntimeError(f"config.json 缺少 schema_version {version} → {version + 1} 的迁移")
        current = dict(step(dict(current)))
        version += 1
        current["schema_version"] = version
    return current


def deploy_state(channel_id: str) -> None:
    target = HERMES_HOME / "state" / "maa"
    ensure_dir(target)
    ensure_dir(target / "runs")
    ensure_dir(target / "am")
    ensure_dir(target / "pm")
    for sub in ("copilot", "copilot/cache", "copilot/searches", "copilot/prepared"):
        ensure_dir(target / sub)

    desired_config = load_json(ROOT / "state" / "config.json", {})
    if isinstance(desired_config, dict):
        # The repository only carries a placeholder; never let it reach disk.
        desired_config["channel_id"] = channel_id
    current_config = load_json(target / "config.json", {})
    if not isinstance(current_config, dict):
        raise RuntimeError("existing MAA config.json is not an object")
    if isinstance(desired_config, dict):
        current_config = migrate_live_config(
            current_config, desired_config.get("schema_version", 1)
        )
    # Wado's MAA / `maa_action config set` 改过的键记在 `config_meta` 里（K3：状态只有一份）。
    # 这些是用户的选择，部署不能拿种子盖回去；没改过的键照旧由仓库拥有。
    meta = current_config.get("config_meta")
    user_edited = tuple(meta) if isinstance(meta, dict) else ()
    preserved_runtime_caches = {
        key: current_config[key]
        for key in (*PRESERVED_RUNTIME_CACHE_KEYS, *user_edited, "config_meta")
        if key in current_config and key != "schema_version"
    }
    current_config.update(desired_config)
    current_config.update(preserved_runtime_caches)
    for retired in ("resource_update_interval_days", *RETIRED_CONFIG_KEYS):
        current_config.pop(retired, None)
    write_json(target / "config.json", current_config)

    for name in ("defaults.json", "plan.json", "last_run.json"):
        path = target / name
        if not path.exists():
            copy_file(ROOT / "state" / name, path, 0o600)
    # 强制硬约束：只吃临期药、不碎石（medicine / stone 每次部署都写死）。
    # 默认关是用户的设置（`defaults set stage`）：用户设的关和空串（「上次的本」）都保留，
    # 只有缺字段或不是字符串时才补 1-7（G9）。
    defaults_path = target / "defaults.json"
    current_defaults = load_json(defaults_path, {})
    if not isinstance(current_defaults, dict):
        raise RuntimeError("existing MAA defaults.json is not an object")
    current_defaults["medicine"] = "expiring"
    current_defaults["stone"] = 0
    if not isinstance(current_defaults.get("stage"), str):
        current_defaults["stage"] = "1-7"
    write_json(defaults_path, current_defaults)

    plan_path = target / "plan.json"
    current_plan = load_json(plan_path, {})
    if not isinstance(current_plan, dict):
        raise RuntimeError("existing MAA plan.json is not an object")
    current_plan.pop("medicine", None)
    current_plan.pop("stone", None)
    write_json(plan_path, current_plan)
    lock = target / "run.lock"
    if not lock.exists():
        write_text(lock, "")


def deploy_maa_config() -> None:
    for source, target in maa_config_file_pairs():
        copy_file(source, target, 0o600)


HERMES_MODE_REFUSAL = (
    "deploy.py 必须带 --standalone：旧 Hermes 模式已在 2026-11-24 切线后移除，"
    "不再允许往 ~/.hermes 写。用法：python3 deploy.py --standalone [--check]"
)


def refuse_legacy_target(target_home: Path) -> None:
    """独立模式的目标目录也不许是 `~/.hermes`：复用 `maa_common.refuse_legacy_hermes_home()`（G12）。"""
    scripts = str(ROOT / "scripts")
    if scripts not in sys.path:
        sys.path.insert(0, scripts)
    import maa_common

    maa_common.refuse_legacy_hermes_home(target_home)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--check", action="store_true", help="only report whether deployment is current (read-only)")
    parser.add_argument("--standalone", action="store_true", help="deploy standalone Wado's MAA home without touching Hermes")
    parser.add_argument("--target-home", default="", help="target home directory for standalone mode")
    args = parser.parse_args(argv)
    if not is_standalone_mode(args.standalone):
        print(HERMES_MODE_REFUSAL, file=sys.stderr)
        return 2
    target_home = resolve_standalone_home(args.target_home)
    try:
        refuse_legacy_target(target_home)
    except RuntimeError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    if args.check:
        report = check_standalone(target_home)
        print(json.dumps(report, ensure_ascii=False))
        return 0 if report["ok"] else 1
    result = deploy_standalone(target_home)
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
