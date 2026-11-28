#!/usr/bin/env python3
"""只读健康报告（docs/PLAN_GUARDRAILS.md §5）。在 `maa-remote/` 里跑：

    python3 tools/health_report.py [--home ~/.wados-maa] [--days 30] [--json]

三块：结构护栏的余量、最近 N 天的场次（`runs/index.jsonl`）、最近 N 天 fix 提交的占比。
默认输出 Markdown（可以直接贴进 HANDOFF），`--json` 输出同样的内容。

**只读**：不写任何文件（连 `__pycache__` 也不留）、不联网、不发通知、不碰 `run.lock`、
不起守护进程；只读源码、`git log` / `git show` 和运行根目录下的 `runs/index.jsonl`。
不 import `scripts/` 下的模块（它们 import 时就按 HOME 算路径），宽读规则照 `maa_common.read_run_index()` 自己写一份。
"""

from __future__ import annotations

import sys

sys.dont_write_bytecode = True  # 只读：import structure 也不留 __pycache__

import argparse  # noqa: E402
import ast  # noqa: E402
import json  # noqa: E402
import os  # noqa: E402
import pwd  # noqa: E402
import re  # noqa: E402
import subprocess  # noqa: E402
from collections import Counter  # noqa: E402
from datetime import datetime, timedelta  # noqa: E402
from pathlib import Path  # noqa: E402
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple  # noqa: E402
from zoneinfo import ZoneInfo  # noqa: E402

TOOLS_DIR = str(Path(__file__).resolve().parent)
if TOOLS_DIR not in sys.path:
    sys.path.insert(0, TOOLS_DIR)
import structure  # noqa: E402

BEIJING = ZoneInfo("Asia/Shanghai")
ROOT = structure.ROOT  # maa-remote/
STRUCTURE_REL = "tools/structure.py"
RUN_INDEX_REL = "state/maa/runs/index.jsonl"
RUN_INDEX_SCHEMA_VERSION = 1  # 同 maa_common.RUN_INDEX_SCHEMA_VERSION
NONE_TEXT = "无"

# ---------------------------------------------------------------------------
# 运行根目录
# ---------------------------------------------------------------------------


class HomeError(Exception):
    """运行根目录指到了已停用的 `~/.hermes`。"""


def _real(path: Path) -> str:
    try:
        return os.path.realpath(path)
    except (OSError, RuntimeError, ValueError):
        return os.path.abspath(path)


def is_legacy_hermes(path: Path) -> bool:
    """同 `maa_common.is_legacy_hermes_home()`：展开、解析符号链接后是不是 `~/.hermes`。"""
    homes = {Path.home()}
    try:
        homes.add(Path(pwd.getpwuid(os.getuid()).pw_dir))
    except (KeyError, OSError):
        pass
    target = _real(path)
    return any(target == _real(home / ".hermes") for home in homes)


def resolve_home(raw: Optional[str], env: Optional[Mapping[str, str]] = None) -> Path:
    """`--home` → `WADOS_MAA_HOME` → `HERMES_HOME` → `~/.wados-maa`（同 `maa_common.resolve_home()`）。"""
    source = os.environ if env is None else env
    text = (raw or source.get("WADOS_MAA_HOME") or source.get("HERMES_HOME") or "").strip()
    home = Path(text).expanduser() if text else Path.home() / ".wados-maa"
    if is_legacy_hermes(home):
        raise HomeError(
            f"运行根目录 {home} 是已停用的 ~/.hermes（2026-11-24 已切线），拒绝读。"
            "改用 --home ~/.wados-maa，或去掉指向 ~/.hermes 的 WADOS_MAA_HOME / HERMES_HOME。"
        )
    return home


# ---------------------------------------------------------------------------
# git（只读：log / show / rev-parse）
# ---------------------------------------------------------------------------


def git(args: List[str], cwd: Path = ROOT) -> Optional[str]:
    try:
        proc = subprocess.run(
            ["git", "-C", str(cwd), *args], capture_output=True, text=True, timeout=30, check=False
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return proc.stdout if proc.returncode == 0 else None


def file_history(rel: str) -> List[Dict[str, str]]:
    """改过 `maa-remote/<rel>` 的提交，最旧的在前。"""
    out = git(["log", "--reverse", "--format=%H%x1f%h%x1f%cI%x1f%s", "--", rel])
    commits = []
    for line in (out or "").splitlines():
        parts = line.split("\x1f", 3)
        if len(parts) == 4:
            commits.append({"sha": parts[0], "short": parts[1], "date": parts[2], "subject": parts[3]})
    return commits


def show_at(sha: str, rel: str) -> Optional[str]:
    return git(["show", f"{sha}:./{rel}"])


def worktree_commit() -> Dict[str, str]:
    return {"sha": "", "short": "工作区", "date": "", "subject": "未提交的改动"}


def short_date(iso: str) -> str:
    try:
        return datetime.fromisoformat(iso).astimezone(BEIJING).strftime("%m-%d %H:%M")
    except ValueError:
        return ""


def commit_text(commit: Optional[Mapping[str, str]]) -> str:
    if not commit:
        return NONE_TEXT
    date = short_date(commit.get("date", "")) if commit.get("date") else ""
    head = f"`{commit.get('short', '')}`" + (f" {date}" if date else "")
    return f"{head} {commit.get('subject', '')}".strip()


# ---------------------------------------------------------------------------
# 1. 护栏余量
# ---------------------------------------------------------------------------

CATEGORIES: Dict[str, Tuple[str, Callable[[Dict[str, Any]], int]]] = {
    "imports": ("依赖方向（上行 import + 环）", lambda s: len(s.get("upward", [])) + len(s.get("cycles", []))),
    "writers": ("多写入方的状态文件", lambda s: len(s.get("files", {}))),
    "invariants": ("缺测试的不变量", lambda s: len(s.get("missing_tests", []))),
    "complexity": ("超阈值的函数", lambda s: len(s.get("functions", {}))),
}

# tools/structure.py 里改了就能绕开护栏的几张表（层表、豁免表要用户放行才能改）。
GUARD_TABLES: Dict[str, Tuple[str, ...]] = {
    "层表": ("LAYERS", "OPS_LAYER"),
    "豁免表": ("PER_RUN_FILE", "TEMP_LABEL", "WRITER_EXEMPT_KINDS", "PRIMITIVE_IMPLS", "_is_lock", "_is_per_run"),
    "路径函数表": ("PATH_FUNCTIONS", "PATH_SEEDS"),
    "复杂度阈值": ("COMPLEXITY_LIMIT", "LINES_LIMIT"),
}


def baseline_counts(data: Mapping[str, Any]) -> Dict[str, int]:
    counts = {}
    for name, (_label, count) in CATEGORIES.items():
        section = data.get(name)
        counts[name] = count(section) if isinstance(section, dict) else 0
    return counts


def last_shrinks(history: List[Tuple[Dict[str, str], Dict[str, int]]]) -> Dict[str, Optional[Dict[str, str]]]:
    """按时间顺序的（提交, 各类条数），返回每类最近一次条数变少的提交；没变少过是 None。"""
    last: Dict[str, Optional[Dict[str, str]]] = {name: None for name in CATEGORIES}
    previous: Optional[Dict[str, int]] = None
    for commit, counts in history:
        if previous is not None:
            for name in CATEGORIES:
                if counts.get(name, 0) < previous.get(name, 0):
                    last[name] = commit
        previous = counts
    return last


def _top_level_items(tree: ast.Module) -> Dict[str, str]:
    found: Dict[str, str] = {}
    for node in tree.body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            found[node.targets[0].id] = ast.dump(node.value)
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.value is not None:
            found[node.target.id] = ast.dump(node.value)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            found[node.name] = ast.dump(node)
    return found


def table_fingerprints(source: str) -> Dict[str, str]:
    """每张表的「指纹」（相关赋值和函数的 AST，不含行号）：注释、空行、搬位置不算改动。"""
    try:
        items = _top_level_items(ast.parse(source))
    except SyntaxError:
        return {}
    return {table: "\n".join(items.get(name, "") for name in names) for table, names in GUARD_TABLES.items()}


def last_changes(history: List[Tuple[Dict[str, str], Dict[str, str]]]) -> Dict[str, Optional[Dict[str, str]]]:
    """按时间顺序的（提交, 表指纹），返回每张表最近一次变了（含第一次出现）的提交。"""
    last: Dict[str, Optional[Dict[str, str]]] = {table: None for table in GUARD_TABLES}
    previous: Dict[str, str] = {}
    for commit, prints in history:
        if not prints:
            continue
        for table in GUARD_TABLES:
            if prints.get(table) != previous.get(table):
                last[table] = commit
        previous = prints
    return last


def _baseline_history() -> List[Tuple[Dict[str, str], Dict[str, int]]]:
    history = []
    for commit in file_history(structure.BASELINE_REL):
        text = show_at(commit["sha"], structure.BASELINE_REL)
        try:
            data = json.loads(text) if text else None
        except ValueError:
            data = None
        if isinstance(data, dict):
            history.append((commit, baseline_counts(data)))
    return history


def _table_history(current_source: str) -> List[Tuple[Dict[str, str], Dict[str, str]]]:
    history = []
    for commit in file_history(STRUCTURE_REL):
        history.append((commit, table_fingerprints(show_at(commit["sha"], STRUCTURE_REL) or "")))
    history.append((worktree_commit(), table_fingerprints(current_source)))
    return history


def ops_writes(project: structure.Project) -> Dict[str, Dict[str, List[str]]]:
    """运维脚本（豁免，不进单写入规则）→ 认出来的文件、认不出目标的写入点所在的函数。"""
    out: Dict[str, Dict[str, List[str]]] = {}
    for site in structure.ops_writes(project):
        entry = out.setdefault(site.module.key, {"files": [], "unresolved": []})
        bucket, value = ("files", site.target) if site.target else ("unresolved", site.func)
        if value not in entry[bucket]:
            entry[bucket].append(value)
    return {key: {name: sorted(values) for name, values in entry.items()} for key, entry in sorted(out.items())}


def guardrail_section(project: structure.Project) -> Dict[str, Any]:
    baseline = structure.load_baseline(project.root)
    current = baseline_counts(baseline)
    history = _baseline_history()
    shrinks = last_shrinks(history + [(worktree_commit(), current)])
    source = (project.root / STRUCTURE_REL).read_text(encoding="utf-8")
    categories = []
    for name, (label, _count) in CATEGORIES.items():
        section = baseline.get(name)
        initial = section.get("initial") if isinstance(section, dict) else None
        categories.append(
            {"name": name, "label": label, "now": current[name], "initial": initial, "last_shrink": shrinks[name]}
        )
    return {
        "categories": categories,
        "tables": last_changes(_table_history(source)),
        "ops_writes": ops_writes(project),
    }


# ---------------------------------------------------------------------------
# 2. 场次
# ---------------------------------------------------------------------------

KIND_LABELS = {"daily": "日常", "copilot": "抄作业"}
PHASE_LABELS = {"am": "早场", "pm": "晚场", "now": "手动", "batch": "一轮", "unknown": "未知"}
STATUS_COLUMNS = ("success", "failed", "cancelled", "skipped")
STATUS_LABELS = {"success": "成功", "failed": "失败", "cancelled": "取消", "skipped": "跳过", "running": "没结束"}
FLAG_FIELDS = ("retries", "restarts", "game_exits", "rescue")
# 没开跑的定时场记成失败（不变量 #74），同 maa_common.UNSTARTED_FAILURES。
UNSTARTED_FAILURES = ("missed", "lock_conflict", "plan_card", "crashed")
LIMITS = "错过、锁冲突、计划卡失败从 #74 上线起才进索引（记成失败、计入分母），之前的场不补，那段成功率偏高。"


def read_run_index(path: Path) -> Dict[str, Any]:
    """同 `maa_common.read_run_index()` 的宽读规则：坏行、不是对象的行、更高 `schema_version` 的行跳过。"""
    result: Dict[str, Any] = {"exists": False, "rows": [], "bad_lines": 0, "newer_lines": 0}
    try:
        raw = path.read_bytes()
    except OSError:
        return result
    result["exists"] = True
    for line in raw.splitlines():
        if not line.strip():
            continue
        try:
            row = json.loads(line.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            row = None
        if not isinstance(row, dict):
            result["bad_lines"] += 1
            continue
        version = row.get("schema_version", 1)
        if not isinstance(version, int) or isinstance(version, bool) or version > RUN_INDEX_SCHEMA_VERSION:
            result["newer_lines"] += 1
            continue
        result["rows"].append(row)
    return result


def parse_time(value: Any) -> Optional[datetime]:
    if not isinstance(value, str):
        return None
    try:
        moment = datetime.fromisoformat(value)
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=BEIJING)
    return moment.astimezone(BEIJING)


def in_window(rows: List[Dict[str, Any]], since: datetime) -> Tuple[List[Dict[str, Any]], int, int]:
    """按 `started_at`（北京时间）留下 `since` 之后的行；返回（窗口内, 窗口外行数, 时间认不出的行数）。"""
    kept, older, untimed = [], 0, 0
    for row in rows:
        started = parse_time(row.get("started_at"))
        if started is None:
            untimed += 1
        elif started < since:
            older += 1
        else:
            kept.append(row)
    return kept, older, untimed


def phase_group(row: Mapping[str, Any]) -> str:
    phase = str(row.get("phase") or "")
    if phase in ("am", "pm", "now"):
        return phase
    if phase.startswith("copilot"):
        return "batch"  # 抄作业一轮的 phase 是 copilot-<token>
    return "unknown"


def success_rate(counts: Mapping[str, int]) -> Optional[float]:
    """成功 /（成功 + 失败 + 取消）；跳过不算。没有分母是 None。"""
    denominator = counts.get("success", 0) + counts.get("failed", 0) + counts.get("cancelled", 0)
    return counts.get("success", 0) / denominator if denominator else None


def _nonzero(value: Any) -> bool:
    return value not in (None, 0, False, "", [], {})


def _wiped_fights(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    wiped = []
    for row in rows:
        fights = row.get("fights")
        for fight in fights if isinstance(fights, list) else []:
            if isinstance(fight, dict) and fight.get("wiped") is True:
                wiped.append({"run": row.get("id"), "stage": fight.get("stage"), "times": fight.get("times")})
    return wiped


def run_stats(rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    groups: Dict[Tuple[str, str], Counter] = {}
    total: Counter = Counter()
    failures: Counter = Counter()
    unstarted: Counter = Counter()
    plan_card_bad = 0
    flags = {field: 0 for field in FLAG_FIELDS}
    for row in rows:
        status = str(row.get("status") or "unknown")
        key = (str(row.get("kind") or "unknown"), phase_group(row))
        groups.setdefault(key, Counter())[status] += 1
        total[status] += 1
        failure = str(row.get("failure") or "（没写）") if status == "failed" else ""
        if failure:
            failures[failure] += 1
        if failure in UNSTARTED_FAILURES:
            unstarted[failure] += 1
        elif row.get("plan_card") in ("failed", "missed"):
            plan_card_bad += 1
        for field in FLAG_FIELDS:
            flags[field] += 1 if _nonzero(row.get(field)) else 0
    kind_order = list(KIND_LABELS)
    phase_order = list(PHASE_LABELS)

    def order(key: Tuple[str, str]) -> Tuple[int, int, str]:
        kind, phase = key
        k = kind_order.index(kind) if kind in kind_order else len(kind_order)
        return (k, phase_order.index(phase), kind)

    return {
        "groups": [
            {"kind": kind, "phase": phase, "counts": dict(counts), "success_rate": success_rate(counts)}
            for (kind, phase), counts in sorted(groups.items(), key=lambda item: order(item[0]))
        ],
        "total": {"counts": dict(total), "success_rate": success_rate(total)},
        "failures": dict(failures.most_common()),
        "unstarted": dict(unstarted.most_common()),
        "plan_card_bad": plan_card_bad,
        "flags": flags,
        "wiped": _wiped_fights(rows),
    }


def run_section(home: Path, days: int, now: datetime) -> Dict[str, Any]:
    path = home / RUN_INDEX_REL
    index = read_run_index(path)
    since = now - timedelta(days=days)
    rows, older, untimed = in_window(index["rows"], since)
    return {
        "index": str(path),
        "exists": index["exists"],
        "since": since.isoformat(timespec="minutes"),
        "rows_read": len(index["rows"]),
        "bad_lines": index["bad_lines"],
        "newer_lines": index["newer_lines"],
        "out_of_window": older,
        "untimed": untimed,
        "in_window": len(rows),
        **run_stats(rows),
        "limits": LIMITS,
    }


# ---------------------------------------------------------------------------
# 3. fix 占比
# ---------------------------------------------------------------------------

AREAS = ("maa-remote", "gui", "ios", "shared")
OTHER_AREA = "其他"
NO_PREFIX = "无前缀"
_TYPE_RE = re.compile(r"^([a-z]+)(?:\([^)]*\))?!?: ")


def commit_type(subject: str) -> Optional[str]:
    match = _TYPE_RE.match(subject)
    return match.group(1) if match else None


# 合仓（11-07）前的提交还是两个旧仓库的路径：按旧仓库特有的顶层目录认回去。
LEGACY_HEADS = {
    "scripts": "maa-remote",
    "tests": "maa-remote",
    "daemon": "maa-remote",
    "config": "maa-remote",
    "state": "maa-remote",
    "skills": "maa-remote",
    "deploy.py": "maa-remote",
    "pyproject.toml": "maa-remote",
    "MeoAsstMac": "gui",
    "MeoAsstMac.xcodeproj": "gui",
    "MeoAsstMacTests": "gui",
    "Vendor": "gui",
    "ExternalTools": "gui",
}


def commit_areas(files: List[str]) -> List[str]:
    """一个提交动了哪些目录。新布局按顶层目录；只有旧仓库路径的提交整个算到那个旧仓库。"""
    heads = {path.split("/", 1)[0] for path in files}
    areas = {head for head in heads if head in AREAS}
    if areas:
        return sorted(areas | ({OTHER_AREA} if heads - areas else set()))
    legacy = {LEGACY_HEADS[head] for head in heads if head in LEGACY_HEADS}
    return sorted(legacy or {OTHER_AREA})


def parse_log(text: str) -> List[Dict[str, Any]]:
    """`git log --format=%x1e%H%x1f%cI%x1f%s --name-only` 的输出 → 提交列表。"""
    commits = []
    for chunk in text.split("\x1e"):
        head, _, rest = chunk.strip("\n").partition("\n")
        parts = head.split("\x1f", 2)
        if len(parts) != 3:
            continue
        files = [line.strip() for line in rest.splitlines() if line.strip()]
        commits.append({"sha": parts[0], "date": parts[1], "subject": parts[2], "files": files})
    return commits


def fix_ratio(types: Mapping[str, int]) -> Optional[float]:
    """fix /（feat + fix + refactor）。没有分母是 None。"""
    denominator = types.get("feat", 0) + types.get("fix", 0) + types.get("refactor", 0)
    return types.get("fix", 0) / denominator if denominator else None


def commit_stats(commits: List[Dict[str, Any]]) -> Dict[str, Any]:
    """各 type 的提交数和 fix 占比，再按改动目录分（一个提交动了几个目录就各算一次）。"""
    by_type: Counter = Counter()
    by_area: Dict[str, Counter] = {area: Counter() for area in (*AREAS, OTHER_AREA)}
    for commit in commits:
        kind = commit_type(str(commit.get("subject", ""))) or NO_PREFIX
        by_type[kind] += 1
        for area in commit_areas(list(commit.get("files", []))):
            by_area[area][kind] += 1
    return {
        "total": len(commits),
        "by_type": dict(by_type.most_common()),
        "fix_ratio": fix_ratio(by_type),
        "by_area": {
            area: {"total": sum(types.values()), "by_type": dict(types.most_common()), "fix_ratio": fix_ratio(types)}
            for area, types in by_area.items()
        },
    }


def commit_section(days: int, now: datetime) -> Dict[str, Any]:
    since = now - timedelta(days=days)
    top = (git(["rev-parse", "--show-toplevel"]) or "").strip()
    out = None
    if top:
        out = git(
            ["log", "--no-merges", f"--since={since.isoformat()}", "--format=%x1e%H%x1f%cI%x1f%s", "--name-only"],
            cwd=Path(top),
        )
    section: Dict[str, Any] = {"since": since.isoformat(timespec="minutes"), "available": out is not None}
    section.update(commit_stats(parse_log(out or "")))
    return section


# ---------------------------------------------------------------------------
# 汇总与输出
# ---------------------------------------------------------------------------


def build_report(home: Path, days: int, now: datetime, project: Optional[structure.Project] = None) -> Dict[str, Any]:
    return {
        "generated_at": now.isoformat(timespec="minutes"),
        "days": days,
        "home": str(home),
        "guardrails": guardrail_section(project or structure.Project(ROOT)),
        "runs": run_section(home, days, now),
        "commits": commit_section(days, now),
    }


def percent(value: Optional[float]) -> str:
    return "—" if value is None else f"{value * 100:.0f}%"


def _counts_text(counts: Mapping[str, int], labels: Optional[Mapping[str, str]] = None) -> str:
    items = [f"{(labels or {}).get(key, key)} {value}" for key, value in counts.items() if value]
    return "、".join(items) or NONE_TEXT


def render_guardrails(section: Mapping[str, Any]) -> List[str]:
    out = ["## 1. 护栏余量", "", "| 白名单 | 现在 | 装的那天 | 最近一次缩小 |", "|---|---|---|---|"]
    for item in section["categories"]:
        initial = "—" if item["initial"] is None else item["initial"]
        out.append(f"| {item['label']} | {item['now']} | {initial} | {commit_text(item['last_shrink'])} |")
    out += ["", f"| `{STRUCTURE_REL}` 里的表 | 最近一次改动 |", "|---|---|"]
    for table, commit in section["tables"].items():
        out.append(f"| {table} | {commit_text(commit)} |")
    out += ["", "运维脚本写的文件（豁免，不进单写入规则；目标多是参数传进来的路径，静态认不出的列函数名）："]
    for module, entry in section["ops_writes"].items():
        parts = ["、".join(f"`{name}`" for name in entry["files"])] if entry["files"] else []
        if entry["unresolved"]:
            parts.append("认不出目标：" + "、".join(f"`{name}()`" for name in entry["unresolved"]))
        out.append(f"- `{module}`：" + "；".join(parts))
    if not section["ops_writes"]:
        out.append(f"- {NONE_TEXT}")
    return out + [""]


def _run_table(section: Mapping[str, Any]) -> List[str]:
    extra = sorted({s for g in section["groups"] for s in g["counts"] if s not in STATUS_COLUMNS})
    columns = list(STATUS_COLUMNS) + extra
    head = " | ".join(STATUS_LABELS.get(s, s) for s in columns)
    out = [f"| 种类 | 场次 | {head} | 成功率 |", "|---|---|" + "---|" * (len(columns) + 1)]
    rows = [(KIND_LABELS.get(g["kind"], g["kind"]), PHASE_LABELS.get(g["phase"], g["phase"]), g) for g in section["groups"]]
    rows.append(("**合计**", "", section["total"]))
    for kind, phase, group in rows:
        cells = " | ".join(str(group["counts"].get(s, 0)) for s in columns)
        out.append(f"| {kind} | {phase} | {cells} | {percent(group['success_rate'])} |")
    return out


def render_runs(section: Mapping[str, Any]) -> List[str]:
    out = ["## 2. 场次", "", f"`{section['index']}`，{short_date(section['since'])} 起（北京时间，按 `started_at`）。"]
    if not section["exists"]:
        return out + ["", "索引文件不存在或读不了。", ""]
    out.append(
        f"读到 {section['rows_read']} 行，窗口内 {section['in_window']} 行；跳过坏行 {section['bad_lines']}、"
        f"更高版本的行 {section['newer_lines']}；窗口外 {section['out_of_window']}、时间认不出 {section['untimed']}。"
    )
    out += ["", *_run_table(section), "", "成功率 = 成功 /（成功 + 失败 + 取消），跳过单列。", ""]
    out.append(f"- 失败原因：{_counts_text(section['failures'])}")
    out.append(f"- 其中没开跑的定时场（错过 / 锁冲突 / 计划卡 / 崩溃）：{_counts_text(section['unstarted'])}")
    out.append(f"- 计划卡没跑成、日常照跑的场：{section['plan_card_bad']}")
    out.append(f"- `retries` / `restarts` / `game_exits` / `rescue` 不为 0 的场数：{_counts_text(section['flags']) if any(section['flags'].values()) else '都是 0'}")
    wiped = "、".join(f"{w['stage']}（{w['run']}）" for w in section["wiped"]) or NONE_TEXT
    out.append(f"- 代理失误的关（`fights` 里 `wiped`）：{wiped}")
    out += ["", f"> 局限：{section['limits']}", ""]
    return out


def render_commits(section: Mapping[str, Any]) -> List[str]:
    out = ["## 3. fix 占比", "", f"`git log --no-merges`，{short_date(section['since'])} 起。"]
    if not section["available"]:
        return out + ["", "跑不了 git log（不在仓库里？）。", ""]
    out.append(
        f"共 {section['total']} 个提交，fix /（feat + fix + refactor）= {percent(section['fix_ratio'])}。"
        f"各 type：{_counts_text(section['by_type'])}。"
    )
    out += ["", f"| 目录 | 提交 | feat | fix | refactor | 其他 type | {NO_PREFIX} | fix 占比 |", "|---|---|---|---|---|---|---|---|"]
    for area, item in section["by_area"].items():
        types = item["by_type"]
        main_types = sum(types.get(t, 0) for t in ("feat", "fix", "refactor"))
        others = item["total"] - main_types - types.get(NO_PREFIX, 0)
        out.append(
            f"| {area} | {item['total']} | {types.get('feat', 0)} | {types.get('fix', 0)} | {types.get('refactor', 0)} "
            f"| {others} | {types.get(NO_PREFIX, 0)} | {percent(item['fix_ratio'])} |"
        )
    return out + ["", "一个提交动了几个目录就在每个目录各算一次。", ""]


def render_markdown(report: Mapping[str, Any]) -> str:
    stamp = parse_time(report["generated_at"])
    when = stamp.strftime("%Y-%m-%d %H:%M") if stamp else report["generated_at"]
    out = [f"# 健康报告（{when} 北京时间，最近 {report['days']} 天）", ""]
    out += render_guardrails(report["guardrails"])
    out += render_runs(report["runs"])
    out += render_commits(report["commits"])
    return "\n".join(out).rstrip("\n") + "\n"


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="只读健康报告：护栏余量、场次、fix 占比")
    parser.add_argument("--home", default="", help="运行根目录（默认 WADOS_MAA_HOME → HERMES_HOME → ~/.wados-maa）")
    parser.add_argument("--days", type=int, default=30, help="看最近几天（默认 30）")
    parser.add_argument("--json", action="store_true", help="输出 JSON")
    args = parser.parse_args(argv)
    if args.days < 1:
        parser.error("--days 至少是 1")
    try:
        home = resolve_home(args.home)
    except HomeError as exc:
        print(exc, file=sys.stderr)
        return 2
    report = build_report(home, args.days, datetime.now(BEIJING))
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        sys.stdout.write(render_markdown(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
