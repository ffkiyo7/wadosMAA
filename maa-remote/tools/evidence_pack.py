#!/usr/bin/env python3
"""按场次 id 一键打包证据（DEV_GUIDE §0.6 原则一）。在 `maa-remote/` 里跑：

    python3 tools/evidence_pack.py [--home ~/.wados-maa] <场次id> [--out <目录>] [--margin 5]

场次 id 是 `runs/index.jsonl` 的 `id`（如 `2026-11-28-am-080001`）；只给「日期-场次」
（如 `2026-11-28-am`）时，那天那一场的行全取。输出一个 zip（默认放 `~/Downloads`），里面：

- 每场一个目录：索引行、`runs/<id>*` 下的产物（战报、进度、日志、计划快照、截图、救场日志）、
  `skip_log.jsonl` 里同日同场的行、`last_run.json`（还是这一场时）、MaaCore `asst.log`
  按场次起止 ± 余量截出的片段、同时间窗里 MaaCore `debug/` 下的截图；
- 共用的：`config.json`、`daemon/scheduler.json`、`depot.json`、`upstream.json`、`plan.json`
  （都是打包时的现状，没有历史版本）、守护进程日志（不带时间戳，整份或末尾）；
- `MANIFEST.md` / `manifest.json`：每个文件的来源、大小、截取范围，缺了什么、为什么。

**脱敏**：不收 `daemon/secrets.json`、TLS 私钥、配对二维码 / 配对文本、Cloudflare 配置和凭据、
`hg_token.txt`；JSON 里名字像密钥的字段一律掩码；所有文本再按已知密钥原文（从上面这些文件里读出来，
只用来比对）和常见形状（Bearer、PEM 私钥、Bark 地址、`token=`）清一遍；打包前最后查一遍，
还有已知密钥原文就拒绝输出。

**只读**：不写运行根目录（`--out` 指到运行根目录或 `~/.hermes` 下面直接拒绝）、不联网、
不碰 `run.lock`、不调 maa-cli；不 import `scripts/` 下的模块。
"""

from __future__ import annotations

import sys

sys.dont_write_bytecode = True  # 只读：import health_report / structure 也不留 __pycache__

import argparse  # noqa: E402
import io  # noqa: E402
import json  # noqa: E402
import os  # noqa: E402
import re  # noqa: E402
import zipfile  # noqa: E402
from datetime import datetime, timedelta, tzinfo  # noqa: E402
from pathlib import Path  # noqa: E402
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple  # noqa: E402

TOOLS_DIR = str(Path(__file__).resolve().parent)
if TOOLS_DIR not in sys.path:
    sys.path.insert(0, TOOLS_DIR)
import health_report  # noqa: E402
from health_report import BEIJING, HomeError, is_legacy_hermes, parse_time, resolve_home  # noqa: E402

STATE_REL = "state/maa"
RUNS_REL = "state/maa/runs"
INDEX_REL = health_report.RUN_INDEX_REL
DAEMON_REL = "daemon"
DAEMON_LOG_REL = "logs/daemon.log"
DEFAULT_MARGIN_MINUTES = 5
DAEMON_LOG_LIMIT = 1 << 20  # 守护进程日志超过 1 MB 只收末尾
DAEMON_LOG_TAIL_LINES = 3000
ASST_SLICE_LIMIT = 40 << 20  # 单个 asst.log 片段最多 40 MB
DEBUG_IMAGE_LIMIT = 40
DEBUG_IMAGE_SUFFIXES = (".png", ".jpg", ".jpeg")
TEXT_SUFFIXES = (".log", ".txt", ".md", ".toml", ".yml", ".yaml")
MASK = "***已掩码***"
MIN_SECRET_LEN = 8

# 共用文件：（运行根目录下的相对路径, 包内路径, 说明, 按字段名掩码）
# depot.json 的键是游戏物品 id（`mod_unlock_token` 之类），按字段名掩码会误伤，只做文本清洗。
SHARED_FILES = (
    (f"{STATE_REL}/config.json", "shared/config.json", "打包时的现状（没有历史版本）", True),
    (f"{DAEMON_REL}/scheduler.json", "shared/scheduler.json", "打包时的现状：各任务最近一次结果和下次触发", True),
    (f"{STATE_REL}/depot.json", "shared/depot.json", "打包时的现状", False),
    (f"{STATE_REL}/upstream.json", "shared/upstream.json", "打包时的现状：最近一次上游更新", True),
    (f"{STATE_REL}/plan.json", "shared/plan.json", "打包时的现状；当场的计划看各场的 runs/<id>.json", True),
)

# 故意不收的文件（写进清单，免得以为漏了）
NEVER_PACKED = (
    f"{DAEMON_REL}/secrets.json（Bark 密钥、Token 哈希）",
    f"{DAEMON_REL}/tls/（证书和私钥）",
    f"{DAEMON_REL}/initial-pairing-qr.png、initial-pairing.txt（配对二维码，含 full Token）",
    f"{DAEMON_REL}/wados-maa-cloudflared.yml、~/.cloudflared/（隧道凭据）",
    f"{STATE_REL}/copilot/hg_token.txt、skland.json（森空岛凭据）",
    f"{DAEMON_REL}/daemon.json（局域网 / 远程地址、设备 UDID；排障用不上）",
)

# 密钥文件：只读出来比对，绝不打进包
SECRET_SOURCES = (
    f"{DAEMON_REL}/secrets.json",
    f"{DAEMON_REL}/daemon.json",
    f"{DAEMON_REL}/initial-pairing.txt",
    f"{STATE_REL}/copilot/hg_token.txt",
    f"{STATE_REL}/copilot/skland.json",
    f"{STATE_REL}/config.json",
)


def default_debug_dir() -> Path:
    """maa-cli 在 macOS 上的数据目录：MaaCore 的 `asst.log` 和 `debug/` 截图在这里。"""
    return Path.home() / "Library" / "Application Support" / "com.loong.maa" / "debug"


def default_out_dir() -> Path:
    return Path.home() / "Downloads"


# ---------------------------------------------------------------------------
# 脱敏
# ---------------------------------------------------------------------------

SENSITIVE_KEY_RE = re.compile(
    r"token|secret|passw|credential|^cred$|cookie|authorization|bearer|webhook|private|api_?key|"
    r"(?:^|_)aes(?:_|$)|device_key|spki|fingerprint|pairing|_key$|^key_|channel_id|hg_",
    re.IGNORECASE,
)

TEXT_PATTERNS: Tuple[Tuple["re.Pattern[str]", str], ...] = (
    (re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?-----END [A-Z0-9 ]*PRIVATE KEY-----", re.S), MASK),
    (re.compile(r"(?i)\b(bearer\s+)[A-Za-z0-9._~+/=-]{8,}"), r"\g<1>" + MASK),
    (re.compile(r"(?i)(https?://[^\s/\"']*day\.app/)[^\s/\"'?#]+"), r"\g<1>" + MASK),
    (re.compile(r"(?i)([?&](?:[a-z_]*token|[a-z_]*key|secret|password)=)[^&\s\"'#]+"), r"\g<1>" + MASK),
    (
        re.compile(r'(?i)("[^"\n]*(?:token|secret|passw|_key|credential|channel_id)[^"\n]*"\s*:\s*)"[^"\n]*"'),
        r'\g<1>"' + MASK + '"',
    ),
    (
        re.compile(r"(?i)\b((?:[a-z_]*token|[a-z_]*secret|password|[a-z_]+_key)\s*[=:]\s*)(?!\*\*\*)[^\s,;\"']{6,}"),
        r"\g<1>" + MASK,
    ),
)


def is_sensitive_key(name: str) -> bool:
    return bool(SENSITIVE_KEY_RE.search(name))


def redact_json(value: Any) -> Any:
    """名字像密钥的字段（不论多深）换成掩码；`null` / 空串原样留着，看得出本来就没有。"""
    if isinstance(value, dict):
        out: Dict[str, Any] = {}
        for key, item in value.items():
            if is_sensitive_key(str(key)) and item not in (None, "", [], {}):
                out[key] = MASK
            else:
                out[key] = redact_json(item)
        return out
    if isinstance(value, list):
        return [redact_json(item) for item in value]
    return value


def _string_leaves(value: Any, only_sensitive: bool, under_sensitive: bool = False) -> Iterable[str]:
    if isinstance(value, dict):
        for key, item in value.items():
            yield from _string_leaves(item, only_sensitive, under_sensitive or is_sensitive_key(str(key)))
    elif isinstance(value, list):
        for item in value:
            yield from _string_leaves(item, only_sensitive, under_sensitive)
    elif isinstance(value, (str, int)) and not isinstance(value, bool):
        if under_sensitive or not only_sensitive:
            yield str(value)


def collect_secrets(home: Path) -> Set[str]:
    """从密钥文件里读出要比对的原文（只在内存里用）。读不到的文件跳过。"""
    found: Set[str] = set()
    for rel in SECRET_SOURCES:
        path = home / rel
        try:
            raw = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        if path.suffix == ".json":
            try:
                data = json.loads(raw)
            except ValueError:
                continue
            found.update(_string_leaves(data, only_sensitive=True))  # 只算名字像密钥的字段
        elif path.name == "initial-pairing.txt":
            found.update(re.findall(r"[A-Za-z0-9_\-+/=]{20,}", raw))
        else:
            found.add(raw.strip())
    return {item for item in found if len(item) >= MIN_SECRET_LEN}


class Scrubber:
    def __init__(self, secrets: Iterable[str]) -> None:
        self.secrets = sorted(set(secrets), key=len, reverse=True)

    def text(self, value: str) -> str:
        for secret in self.secrets:
            if secret in value:
                value = value.replace(secret, MASK)
        for pattern, repl in TEXT_PATTERNS:
            value = pattern.sub(repl, value)
        return value

    def leaks(self, data: bytes) -> List[str]:
        """包里还剩的密钥原文（只报类别和长度，不回显原文）。"""
        hits = [f"已知密钥（{len(secret)} 字）" for secret in self.secrets if secret.encode("utf-8") in data]
        if re.search(rb"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----", data):
            hits.append("PEM 私钥")
        return hits


class LeakError(Exception):
    """脱敏后仍查到密钥原文：拒绝输出。"""


# ---------------------------------------------------------------------------
# 场次
# ---------------------------------------------------------------------------

RUN_SUFFIX_RE = re.compile(r"-\d{6}$")
FILE_SUFFIX_RE = re.compile(r"^(?:\.|-[A-Za-z])")


def match_rows(rows: List[Dict[str, Any]], query: str) -> List[Dict[str, Any]]:
    """`id` 完全相同的行；没有就按「日期-场次」取那天那一场的全部行（`<query>-HHMMSS`）。"""
    exact = [row for row in rows if row.get("id") == query]
    if exact:
        return exact
    prefix = query + "-"
    return [
        row
        for row in rows
        if isinstance(row.get("id"), str)
        and row["id"].startswith(prefix)
        and RUN_SUFFIX_RE.fullmatch(row["id"][len(query) :])
    ]


def run_files(runs_dir: Path, run_id: str) -> List[Path]:
    """`runs/` 下属于这一场的文件：`<id>.*`、`<id>-report.json`、`<id>-fallback.log` 等。
    `2026-11-28-am` 不会带上 `2026-11-28-am-080001.*`（后缀是数字的是另一场）。"""
    try:
        names = sorted(os.listdir(runs_dir))
    except OSError:
        return []
    found = []
    for name in names:
        if name.startswith(run_id) and FILE_SUFFIX_RE.match(name[len(run_id) :]):
            path = runs_dir / name
            if path.is_file():
                found.append(path)
    return found


def run_window(row: Dict[str, Any], margin: timedelta) -> Optional[Tuple[datetime, datetime]]:
    start = parse_time(row.get("started_at"))
    if start is None:
        return None
    end = parse_time(row.get("finished_at")) or start
    return start - margin, end + margin


def missing_reason(row: Dict[str, Any], field: Optional[str]) -> str:
    if row.get("recorded_at"):
        return "没开跑（守护进程补记的行），本来就没有产物"
    if row.get("status") == "skipped":
        return "跳过的场没开游戏，本来就没有"
    if field and row.get(field) is None:
        return f"索引行的 `{field}` 是 null（没开游戏或开游戏前就出错的场没有）"
    return "文件不在（可能已按 retention_days 清理）"


# 日常场应有的产物：（文件名后缀, 索引字段, 说明）
DAILY_ARTIFACTS = (
    ("-report.json", "report", "战报"),
    (".progress.json", "progress", "进度文件"),
    (".log", "log", "maa-cli 日志"),
    (".json", None, "计划快照"),
    (".png", None, "主页截图"),
)


# ---------------------------------------------------------------------------
# 日志截取
# ---------------------------------------------------------------------------

ASST_TS_RE = re.compile(rb"^\[(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})")


def slice_timestamped(
    path: Path, start: datetime, end: datetime, tz: Optional[tzinfo], limit: int = ASST_SLICE_LIMIT
) -> Optional[Dict[str, Any]]:
    """按行首 `[YYYY-MM-DD HH:MM:SS` 截 [start, end] 的行（MaaCore 写本机时间）。
    没时间戳的续行跟着前一行走。读不到返回 None；时间窗里一行都没有时 `text` 是空串。"""
    lo = start.astimezone(tz).strftime("%Y-%m-%d %H:%M:%S").encode()
    hi = end.astimezone(tz).strftime("%Y-%m-%d %H:%M:%S").encode()
    chunks: List[bytes] = []
    size = 0
    first = last = 0
    truncated = False
    inside = False
    try:
        with path.open("rb") as handle:
            for number, line in enumerate(handle, 1):
                match = ASST_TS_RE.match(line)
                if match:
                    stamp = match.group(1)
                    if stamp > hi:
                        break
                    inside = stamp >= lo
                if not inside:
                    continue
                if size + len(line) > limit:
                    truncated = True
                    break
                chunks.append(line)
                size += len(line)
                first = first or number
                last = number
    except OSError:
        return None
    return {
        "text": b"".join(chunks).decode("utf-8", errors="replace"),
        "first_line": first,
        "last_line": last,
        "truncated": truncated,
        "from": lo.decode(),
        "to": hi.decode(),
    }


def debug_images(debug_dir: Path, start: datetime, end: datetime) -> Tuple[List[Path], int]:
    """MaaCore `debug/<子目录>/` 下修改时间落在时间窗里的截图；最多 DEBUG_IMAGE_LIMIT 张，返回（图, 超出没收的张数）。"""
    lo, hi = start.timestamp(), end.timestamp()
    hits: List[Tuple[float, Path]] = []
    try:
        subdirs = [entry for entry in sorted(debug_dir.iterdir()) if entry.is_dir()]
    except OSError:
        return [], 0
    for sub in subdirs:
        try:
            entries = list(sub.iterdir())
        except OSError:
            continue
        for entry in entries:
            if entry.suffix.lower() not in DEBUG_IMAGE_SUFFIXES:
                continue
            try:
                mtime = entry.stat().st_mtime
            except OSError:
                continue
            if lo <= mtime <= hi and entry.is_file():
                hits.append((mtime, entry))
    hits.sort()
    return [path for _, path in hits[:DEBUG_IMAGE_LIMIT]], max(0, len(hits) - DEBUG_IMAGE_LIMIT)


def tail_lines(text: str, count: int) -> str:
    lines = text.splitlines(keepends=True)
    return "".join(lines[-count:])


# ---------------------------------------------------------------------------
# 打包
# ---------------------------------------------------------------------------


def _size_text(size: int) -> str:
    if size < 1024:
        return f"{size} B"
    if size < 1 << 20:
        return f"{size / 1024:.1f} KB"
    return f"{size / (1 << 20):.1f} MB"


class Pack:
    def __init__(self, scrubber: Scrubber) -> None:
        self.scrubber = scrubber
        self.files: Dict[str, bytes] = {}
        self.entries: List[Dict[str, Any]] = []
        self.missing: List[Dict[str, str]] = []

    def put(self, arcname: str, data: bytes, source: str, note: str = "") -> None:
        self.files[arcname] = data
        self.entries.append({"path": arcname, "source": source, "size": len(data), "note": note})

    def miss(self, what: str, why: str) -> None:
        self.missing.append({"what": what, "why": why})

    def put_text(self, arcname: str, text: str, source: str, note: str = "") -> None:
        self.put(arcname, self.scrubber.text(text).encode("utf-8"), source, note)

    def put_json(self, arcname: str, value: Any, source: str, note: str = "", redact_keys: bool = True) -> None:
        text = json.dumps(redact_json(value) if redact_keys else value, ensure_ascii=False, indent=2) + "\n"
        self.put_text(arcname, text, source, note)

    def put_file(self, arcname: str, path: Path, note: str = "", redact_keys: bool = True) -> bool:
        """按后缀收一个文件：JSON / JSONL 先按字段掩码，文本按原文和形状清洗，图片原样。"""
        try:
            raw = path.read_bytes()
        except OSError as exc:
            self.miss(arcname, f"读不出 {path}：{type(exc).__name__}")
            return False
        suffix = path.suffix.lower()
        if suffix in DEBUG_IMAGE_SUFFIXES:
            self.put(arcname, raw, str(path), note)
            return True
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            self.miss(arcname, f"{path} 不是 UTF-8 文本也不是图片，没收")
            return False
        if suffix == ".json":
            try:
                self.put_json(arcname, json.loads(text), str(path), note, redact_keys)
                return True
            except ValueError:
                note = (note + "；" if note else "") + "JSON 解析不了，按文本清洗"
        elif suffix == ".jsonl":
            self.put_text(arcname, redact_jsonl(text), str(path), note)
            return True
        self.put_text(arcname, text, str(path), note)
        return True


def redact_jsonl(text: str) -> str:
    out = []
    for line in text.splitlines():
        try:
            out.append(json.dumps(redact_json(json.loads(line)), ensure_ascii=False))
        except ValueError:
            out.append(line)
    return "".join(line + "\n" for line in out)


def pack_row(
    pack: Pack, home: Path, row: Dict[str, Any], margin: timedelta, debug_dir: Path, log_tz: Optional[tzinfo]
) -> Dict[str, Any]:
    run_id = str(row["id"])
    base = run_id
    runs_dir = home / RUNS_REL
    pack.put_json(f"{base}/index_row.json", row, f"{home / INDEX_REL}", "索引里这一场的行")

    files = run_files(runs_dir, run_id)
    names = {path.name for path in files}
    for path in files:
        pack.put_file(f"{base}/runs/{path.name}", path)
    # 索引行指向 runs/ 以外的产物（例如抄作业的 snapshot）
    for field in ("report", "progress", "log", "snapshot"):
        value = row.get(field)
        if not isinstance(value, str) or not value:
            continue
        target = Path(value)
        if target.name in names or target.parent == runs_dir:
            continue
        if not str(os.path.realpath(target)).startswith(os.path.realpath(home) + os.sep):
            pack.miss(f"{run_id} 的 {field}", f"索引里的路径 {value} 不在运行根目录下，没收")
        elif target.is_file():
            pack.put_file(f"{base}/{field}/{target.name}", target)
        else:
            pack.miss(f"{run_id} 的 {field}（{value}）", missing_reason(row, field))
    if row.get("kind") == "daily":
        for suffix, field, label in DAILY_ARTIFACTS:
            if run_id + suffix not in names:
                pack.miss(f"{run_id} 的{label}（runs/{run_id}{suffix}）", missing_reason(row, field))

    _pack_skip_log(pack, home, row, base)
    _pack_last_run(pack, home, run_id, base)

    window = run_window(row, margin)
    info: Dict[str, Any] = {"id": run_id, "status": row.get("status"), "failure": row.get("failure")}
    if window is None:
        pack.miss(f"{run_id} 的 MaaCore 日志和截图", "索引行的 started_at 认不出，定不了时间窗")
        return info
    info["window"] = [window[0].isoformat(), window[1].isoformat()]
    _pack_asst(pack, debug_dir, window, log_tz, base, run_id)
    images, dropped = debug_images(debug_dir, *window)
    for path in images:
        pack.put_file(f"{base}/maacore-debug/{path.parent.name}/{path.name}", path, "修改时间在时间窗里")
    if dropped:
        pack.miss(f"{run_id} 的 MaaCore 截图", f"时间窗里共 {len(images) + dropped} 张，只收了最早的 {len(images)} 张")
    return info


def _pack_skip_log(pack: Pack, home: Path, row: Dict[str, Any], base: str) -> None:
    path = home / STATE_REL / "skip_log.jsonl"
    try:
        raw = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        pack.miss(f"{base} 的「跳过本场」记录", f"{path} 不在（还没人设过跳过，或 #75 部署前）")
        return
    date, phase = str(row["id"])[:10], row.get("phase")
    kept = []
    for line in raw.splitlines():
        try:
            item = json.loads(line)
        except ValueError:
            continue
        if isinstance(item, dict) and item.get("date") == date and item.get("phase") == phase:
            kept.append(line)
    if kept:
        pack.put_text(
            f"{base}/skip_log.jsonl", redact_jsonl("\n".join(kept)), str(path), f"只留 date={date} phase={phase} 的行"
        )
    else:
        pack.miss(f"{base} 的「跳过本场」记录", f"{path.name} 里没有 {date} {phase} 的行")


def _pack_last_run(pack: Pack, home: Path, run_id: str, base: str) -> None:
    path = home / STATE_REL / "last_run.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError):
        return
    if isinstance(data, dict) and data.get("run_id") == run_id:
        pack.put_json(f"{base}/last_run.json", data, str(path), "last_run.json 还是这一场")


def _pack_asst(
    pack: Pack,
    debug_dir: Path,
    window: Tuple[datetime, datetime],
    log_tz: Optional[tzinfo],
    base: str,
    run_id: str,
) -> None:
    found = False
    for name in ("asst.bak.log", "asst.log"):
        path = debug_dir / name
        if not path.is_file():
            continue
        cut = slice_timestamped(path, window[0], window[1], log_tz)
        if cut is None or not cut["text"]:
            continue
        found = True
        note = f"{cut['from']} ～ {cut['to']}（本机时间），第 {cut['first_line']}～{cut['last_line']} 行"
        if cut["truncated"]:
            note += f"；超过 {_size_text(ASST_SLICE_LIMIT)} 截断"
        pack.put_text(f"{base}/maacore/{name}", cut["text"], str(path), note)
    if not found:
        pack.miss(
            f"{run_id} 的 MaaCore asst.log 片段",
            f"{debug_dir} 下的 asst.log / asst.bak.log 不在，或时间窗里一行都没有（asst.log 满 64 MB 轮转，更早的已覆盖）",
        )


def pack_shared(pack: Pack, home: Path) -> None:
    for rel, arcname, note, redact_keys in SHARED_FILES:
        path = home / rel
        if path.is_file():
            pack.put_file(arcname, path, note, redact_keys)
        else:
            pack.miss(arcname, f"{path} 不在")
    path = home / DAEMON_LOG_REL
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        pack.miss("守护进程日志", f"{path} 不在")
        return
    if len(text.encode("utf-8")) > DAEMON_LOG_LIMIT:
        pack.put_text("shared/daemon.log", tail_lines(text, DAEMON_LOG_TAIL_LINES), str(path),
                      f"不带时间戳、截不了时间窗；只收末尾 {DAEMON_LOG_TAIL_LINES} 行")
    else:
        pack.put_text("shared/daemon.log", text, str(path), "不带时间戳、截不了时间窗；整份")


def render_manifest(meta: Dict[str, Any], pack: Pack) -> str:
    lines = [
        f"# 证据包 {meta['query']}",
        "",
        f"- 打包时间：{meta['generated_at']}（北京时间）",
        f"- 运行根目录：`{meta['home']}`",
        f"- 时间窗余量：前后各 {meta['margin_minutes']} 分钟",
        "",
        "## 场次",
        "",
        "| id | status | failure | 时间窗 |",
        "|---|---|---|---|",
    ]
    for run in meta["runs"]:
        window = " ～ ".join(run.get("window") or ["认不出"])
        lines.append(f"| {run['id']} | {run.get('status')} | {run.get('failure') or ''} | {window} |")
    lines += ["", "## 文件", "", "| 包内路径 | 来源 | 大小 | 说明 |", "|---|---|---|---|"]
    for entry in pack.entries:
        lines.append(f"| `{entry['path']}` | `{entry['source']}` | {_size_text(entry['size'])} | {entry['note']} |")
    lines += ["", "## 缺了什么", ""]
    lines += [f"- {item['what']}：{item['why']}" for item in pack.missing] or ["- 无"]
    lines += ["", "## 故意不收（脱敏）", ""]
    lines += [f"- {item}" for item in NEVER_PACKED]
    lines += [
        "",
        f"JSON 里名字像密钥的字段换成 `{MASK}`；文本按已知密钥原文和常见形状（Bearer、PEM 私钥、Bark 地址、`token=`）清洗。",
        "",
    ]
    return "\n".join(lines)


def build_pack(
    home: Path,
    query: str,
    *,
    margin: timedelta,
    debug_dir: Path,
    log_tz: Optional[tzinfo] = None,
    now: Optional[datetime] = None,
) -> Tuple[Dict[str, bytes], Dict[str, Any]]:
    """收齐证据，返回（包内路径 → 内容, 清单）。找不到场次抛 LookupError，查到密钥原文抛 LeakError。"""
    index = health_report.read_run_index(home / INDEX_REL)
    if not index["exists"]:
        raise LookupError(f"{home / INDEX_REL} 不在")
    rows = match_rows(index["rows"], query)
    if not rows:
        raise LookupError(f"索引里没有 {query}（给完整 id，或「日期-场次」如 2026-11-28-am）")
    pack = Pack(Scrubber(collect_secrets(home)))
    runs = [pack_row(pack, home, row, margin, debug_dir, log_tz) for row in rows]
    pack_shared(pack, home)
    meta = {
        "query": query,
        "generated_at": (now or datetime.now(BEIJING)).astimezone(BEIJING).isoformat(timespec="seconds"),
        "home": str(home),
        "margin_minutes": int(margin.total_seconds() // 60),
        "runs": runs,
    }
    manifest = dict(meta, files=pack.entries, missing=pack.missing, never_packed=list(NEVER_PACKED))
    pack.files["MANIFEST.md"] = render_manifest(meta, pack).encode("utf-8")
    pack.files["manifest.json"] = (json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    leaks = [f"{name}：{hit}" for name, data in pack.files.items() for hit in pack.scrubber.leaks(data)]
    if leaks:
        raise LeakError("脱敏后仍查到密钥，拒绝输出：" + "；".join(leaks))
    return pack.files, manifest


def check_out_dir(out: Path, home: Path) -> None:
    """输出目录不能在运行根目录或 `~/.hermes` 下面（线上保持只读）。"""
    target = os.path.realpath(out)
    root = os.path.realpath(home)
    if target == root or target.startswith(root + os.sep):
        raise HomeError(f"--out {out} 在运行根目录 {home} 下面；运行根目录只读，换个地方")
    probe = Path(target)
    for parent in (probe, *probe.parents):
        if is_legacy_hermes(parent):
            raise HomeError(f"--out {out} 在已停用的 ~/.hermes 下面，换个地方")


def write_zip(files: Dict[str, bytes], out_dir: Path, name: str) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"{name}.zip"
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for arcname, data in files.items():
            archive.writestr(f"{name}/{arcname}", data)
    tmp = path.with_name(path.name + ".part")
    tmp.write_bytes(buffer.getvalue())
    os.replace(tmp, path)
    return path


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="按场次 id 一键打包证据（只读，脱敏）")
    parser.add_argument("run_id", help="场次 id（如 2026-11-28-am-080001），或「日期-场次」（如 2026-11-28-am）")
    parser.add_argument("--home", default="", help="运行根目录（默认 WADOS_MAA_HOME → HERMES_HOME → ~/.wados-maa）")
    parser.add_argument("--out", default="", help="输出目录（默认 ~/Downloads）")
    parser.add_argument("--margin", type=int, default=DEFAULT_MARGIN_MINUTES, help="时间窗前后余量（分钟，默认 5）")
    parser.add_argument("--maa-debug-dir", default="", help="MaaCore asst.log 所在目录（默认 maa-cli 数据目录下的 debug/）")
    args = parser.parse_args(argv)
    if args.margin < 0:
        parser.error("--margin 不能是负数")
    out = Path(args.out).expanduser() if args.out else default_out_dir()
    try:
        home = resolve_home(args.home)
        check_out_dir(out, home)
    except HomeError as exc:
        print(exc, file=sys.stderr)
        return 2
    debug_dir = Path(args.maa_debug_dir).expanduser() if args.maa_debug_dir else default_debug_dir()
    now = datetime.now(BEIJING)
    try:
        files, manifest = build_pack(
            home, args.run_id, margin=timedelta(minutes=args.margin), debug_dir=debug_dir, now=now
        )
    except LookupError as exc:
        print(exc, file=sys.stderr)
        return 1
    except LeakError as exc:
        print(exc, file=sys.stderr)
        return 3
    path = write_zip(files, out, f"evidence-{args.run_id}-{now.strftime('%Y%m%d-%H%M%S')}")
    print(f"{path}（{len(manifest['files'])} 个文件，缺 {len(manifest['missing'])} 项，见包里的 MANIFEST.md）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
