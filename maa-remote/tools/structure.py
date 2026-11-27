#!/usr/bin/env python3
"""结构护栏的分析器（docs/PLAN_GUARDRAILS.md）：读源码算出「现状」，和白名单比。

- 只读源码（`ast`），**不 import `scripts/` 下的模块**：它们 import 时就按 HOME 算路径、读配置。
- 白名单在 `tests/structure_baseline.json`，守护它的单测在 `tests/test_structure.py`。
  比较规则四类都一样：现状有、白名单没有 → 新违规；白名单有、现状已没有或变好 → 白名单过期；
  一致才过。报错写明哪个文件哪一行、违反哪条、怎么改，过期的直接给出改好的那一行 JSON。
- **层表（`LAYERS`）和豁免表只能在用户放行后改**：改它们也能绕开护栏。

手动看现状：`python3 tools/structure.py`（只读，什么都不写）；
`python3 tools/structure.py --baseline` 把按现状算出的白名单打到标准输出（不落盘）。
"""

from __future__ import annotations

import argparse
import ast
import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Optional, Tuple

ROOT = Path(__file__).resolve().parents[1]
BASELINE_REL = "tests/structure_baseline.json"
MAIN_REF = "main"

# ---------------------------------------------------------------------------
# 源码遍历（四道护栏共用）
# ---------------------------------------------------------------------------


class Module:
    """一个被分析的源文件。`key` 是它在报错和白名单里的名字。

    - `scripts/maa_common.py` → `maa_common`（就是 import 用的名字）
    - `deploy.py` → `deploy`
    - `daemon/cutover.py` → `daemon/cutover`（运维脚本，没人 import 它们）
    """

    def __init__(self, key: str, rel: str, path: Path, kind: str) -> None:
        self.key = key
        self.rel = rel
        self.path = path
        self.kind = kind  # "script" / "daemon" / "deploy"
        self._source: Optional[str] = None
        self._tree: Optional[ast.Module] = None

    @property
    def source(self) -> str:
        if self._source is None:
            self._source = self.path.read_text(encoding="utf-8")
        return self._source

    @property
    def tree(self) -> ast.Module:
        if self._tree is None:
            self._tree = ast.parse(self.source, filename=self.rel)
        return self._tree

    def __repr__(self) -> str:
        return f"Module({self.key!r})"


class Project:
    """一棵源码树（默认是本仓库的 `maa-remote/`；自测时指向临时目录）。解析结果按实例缓存。"""

    def __init__(self, root: Path = ROOT, *, layers: Optional[Dict[str, int]] = None) -> None:
        self.root = Path(root)
        self.layers = dict(LAYERS if layers is None else layers)
        self._modules: Optional[List[Module]] = None
        self._cache: Dict[str, Any] = {}

    def modules(self) -> List[Module]:
        if self._modules is None:
            found: List[Module] = []
            for path in sorted((self.root / "scripts").glob("*.py")):
                found.append(Module(path.stem, f"scripts/{path.name}", path, "script"))
            for path in sorted((self.root / "daemon").glob("*.py")):
                found.append(Module(f"daemon/{path.stem}", f"daemon/{path.name}", path, "daemon"))
            deploy = self.root / "deploy.py"
            if deploy.is_file():
                found.append(Module("deploy", "deploy.py", deploy, "deploy"))
            self._modules = found
        return self._modules

    def module(self, key: str) -> Optional[Module]:
        for module in self.modules():
            if module.key == key:
                return module
        return None

    def scripts(self) -> List[Module]:
        return [module for module in self.modules() if module.kind == "script"]

    def importable(self) -> Dict[str, Module]:
        """import 语句里的名字 → 模块。`scripts/` 平铺在 sys.path 上；`deploy` 只有测试 import。"""
        names = {module.key: module for module in self.modules() if module.kind != "daemon"}
        for module in self.modules():
            if module.kind == "daemon":
                names.setdefault(module.path.stem, module)
        return names

    def cached(self, name: str, compute: Any) -> Any:
        if name not in self._cache:
            self._cache[name] = compute()
        return self._cache[name]


def iter_functions(tree: ast.AST, prefix: str = "") -> Iterator[Tuple[str, ast.AST]]:
    """所有函数（含方法和嵌套函数），名字是 `类.方法`、`外层.内层`。同名重复定义的加 `@2`、`@3`。"""
    seen: Dict[str, int] = {}

    def walk(node: ast.AST, scope: str) -> Iterator[Tuple[str, ast.AST]]:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                name = f"{scope}{child.name}"
                seen[name] = seen.get(name, 0) + 1
                if seen[name] > 1:
                    name = f"{name}@{seen[name]}"
                yield name, child
                yield from walk(child, f"{name}.")
            elif isinstance(child, ast.ClassDef):
                yield from walk(child, f"{scope}{child.name}.")
            else:
                yield from walk(child, scope)

    yield from walk(tree, prefix)


def enclosing_functions(tree: ast.AST) -> Dict[int, str]:
    """`id(节点)` → 它所在的最内层函数名（同 `iter_functions()` 的命名）；模块顶层不在表里。"""
    owner: Dict[int, str] = {}
    for name, func in iter_functions(tree):
        for node in ast.walk(func):
            owner[id(node)] = name  # 外层先写、内层后写，最终留下最内层
    return owner


# ---------------------------------------------------------------------------
# 白名单文件
# ---------------------------------------------------------------------------


def load_baseline(root: Path = ROOT) -> Dict[str, Any]:
    return json.loads((Path(root) / BASELINE_REL).read_text(encoding="utf-8"))


def entry_line(key: Any, value: Any = None, *, mapping: bool) -> str:
    """白名单里的一行（和 `dump_baseline()` 写出来的格式一致），报错里给出来直接粘。"""
    if mapping:
        return f"{json.dumps(key, ensure_ascii=False)}: {json.dumps(value, ensure_ascii=False)}"
    return json.dumps(key, ensure_ascii=False)


def dump_baseline(data: Dict[str, Any]) -> str:
    """一条一行：diff 按行看得清，报错给出的那一行能直接替换。"""
    out = ["{"]
    sections = list(data.items())
    for s_index, (section, body) in enumerate(sections):
        s_comma = "," if s_index < len(sections) - 1 else ""
        if not isinstance(body, dict):
            out.append(f"  {json.dumps(section, ensure_ascii=False)}: {json.dumps(body, ensure_ascii=False)}{s_comma}")
            continue
        out.append(f"  {json.dumps(section, ensure_ascii=False)}: {{")
        fields = list(body.items())
        for f_index, (field, value) in enumerate(fields):
            f_comma = "," if f_index < len(fields) - 1 else ""
            head = f"    {json.dumps(field, ensure_ascii=False)}: "
            if isinstance(value, list) and value:
                out.append(head + "[")
                for i, item in enumerate(value):
                    comma = "," if i < len(value) - 1 else ""
                    out.append(f"      {entry_line(item, mapping=False)}{comma}")
                out.append(f"    ]{f_comma}")
            elif isinstance(value, dict) and value:
                out.append(head + "{")
                items = list(value.items())
                for i, (key, item) in enumerate(items):
                    comma = "," if i < len(items) - 1 else ""
                    out.append(f"      {entry_line(key, item, mapping=True)}{comma}")
                out.append(f"    }}{f_comma}")
            else:
                out.append(head + json.dumps(value, ensure_ascii=False) + f_comma)
        out.append(f"  }}{s_comma}")
    out.append("}")
    return "\n".join(out) + "\n"


def _stale(where: str, old: str, new: Optional[str], why: str) -> str:
    if new is None:
        return (
            f"白名单过期（{BASELINE_REL} 的 {where}）：{why}。\n"
            f"  删掉这一行：\n    {old}"
        )
    return (
        f"白名单过期（{BASELINE_REL} 的 {where}）：{why}。\n"
        f"  把\n    {old}\n  改成\n    {new}"
    )


# ---------------------------------------------------------------------------
# 护栏一：依赖方向分 5 层（PLAN_GUARDRAILS §2.1）
# ---------------------------------------------------------------------------

LAYER_NAMES = {0: "L0 基础", 1: "L1 设施", 2: "L2 领域", 3: "L3 流程", 4: "L4 入口与服务"}

# **只能在用户放行后改**。`daemon/*.py`、`deploy.py` 固定在 L4，不用列。
LAYERS: Dict[str, int] = {
    "maa_common": 0,
    "maa_playcover": 1,
    "maa_notify": 1,
    "maa_tls": 1,
    "maa_upstream": 1,
    "maa_gamedata": 1,
    "maa_settings": 1,
    "maa_copilot": 2,
    "maa_clearing": 2,
    "maa_farming": 2,
    "maa_skland": 2,
    "maa_daily": 3,
    "maa_depot": 3,
    "maa_plan_card": 3,
    "maa_activity_watch": 3,
    "maa_copilot_worker": 3,
    "maa_ios_resign": 3,
    "maa_schedule": 3,
    "maa_action": 4,
    "maa_api": 4,
    "maa_daemon": 4,
}
OPS_LAYER = 4


class ImportSite:
    def __init__(self, src: Module, dst: str, line: int, *, lazy: bool, type_checking: bool) -> None:
        self.src = src
        self.dst = dst
        self.line = line
        self.lazy = lazy
        self.type_checking = type_checking

    def where(self) -> str:
        tags = []
        if self.lazy:
            tags.append("函数内延迟 import")
        if self.type_checking:
            tags.append("if TYPE_CHECKING")
        tag = f"（{'，'.join(tags)}）" if tags else ""
        return f"{self.src.rel}:{self.line} import {self.dst}{tag}"


def _is_type_checking(test: ast.expr) -> bool:
    if isinstance(test, ast.Name):
        return test.id == "TYPE_CHECKING"
    return isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING"


def import_sites(project: Project) -> List[ImportSite]:
    """所有模块之间的 import（只算本树里的模块），含函数里的延迟 import 和 `if TYPE_CHECKING:`。"""

    def compute() -> List[ImportSite]:
        names = project.importable()
        sites: List[ImportSite] = []
        for module in project.modules():

            def visit(node: ast.AST, lazy: bool, tc: bool, module: Module = module) -> None:
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
                    lazy = True
                if isinstance(node, ast.If) and _is_type_checking(node.test):
                    for child in node.body:
                        visit(child, lazy, True)
                    for child in node.orelse:
                        visit(child, lazy, tc)
                    return
                targets: List[str] = []
                if isinstance(node, ast.Import):
                    targets = [alias.name.split(".")[0] for alias in node.names]
                elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                    targets = [node.module.split(".")[0]]
                for target in targets:
                    found = names.get(target)
                    if found is not None and found.key != module.key:
                        sites.append(ImportSite(module, found.key, getattr(node, "lineno", 0), lazy=lazy, type_checking=tc))
                for child in ast.iter_child_nodes(node):
                    visit(child, lazy, tc)

            visit(module.tree, False, False)
        return sites

    return project.cached("import_sites", compute)


def layer_of(project: Project, module: Module) -> Optional[int]:
    if module.kind != "script":
        return OPS_LAYER
    return project.layers.get(module.key)


def upward_key(src: str, dst: str) -> str:
    return f"{src} -> {dst}"


def import_state(project: Project) -> Dict[str, Any]:
    """现状：`upward` 上行边 → 出现的地方；`cycles` 全图（不含 TYPE_CHECKING）的强连通分量；
    `unlayered` 不在层表里的 `scripts/` 模块；`missing` 层表里有、源码里没有的模块。"""
    by_key = {module.key: module for module in project.modules()}
    upward: Dict[str, List[ImportSite]] = {}
    graph: Dict[str, Dict[str, List[ImportSite]]] = {module.key: {} for module in project.modules()}
    unlayered = sorted(module.key for module in project.scripts() if module.key not in project.layers)
    for site in import_sites(project):
        src_layer = layer_of(project, site.src)
        dst_layer = layer_of(project, by_key[site.dst])
        if src_layer is not None and dst_layer is not None and dst_layer > src_layer:
            upward.setdefault(upward_key(site.src.key, site.dst), []).append(site)
        if not site.type_checking:
            graph[site.src.key].setdefault(site.dst, []).append(site)
    script_keys = {module.key for module in project.scripts()}
    missing = sorted(key for key in project.layers if key not in script_keys)
    return {
        "upward": upward,
        "cycles": strongly_connected(graph),
        "graph": graph,
        "unlayered": unlayered,
        "missing": missing,
    }


def strongly_connected(graph: Dict[str, Dict[str, Any]]) -> List[List[str]]:
    """Tarjan：返回含环的强连通分量（≥2 个模块，或自己 import 自己），各自排好序。"""
    index: Dict[str, int] = {}
    low: Dict[str, int] = {}
    stack: List[str] = []
    on_stack: set = set()
    result: List[List[str]] = []
    counter = [0]

    def connect(node: str) -> None:
        index[node] = low[node] = counter[0]
        counter[0] += 1
        stack.append(node)
        on_stack.add(node)
        for nxt in sorted(graph.get(node, {})):
            if nxt not in index:
                connect(nxt)
                low[node] = min(low[node], low[nxt])
            elif nxt in on_stack:
                low[node] = min(low[node], index[nxt])
        if low[node] == index[node]:
            component = []
            while True:
                top = stack.pop()
                on_stack.discard(top)
                component.append(top)
                if top == node:
                    break
            if len(component) > 1 or node in graph.get(node, {}):
                result.append(sorted(component))

    limit = sys.getrecursionlimit()
    sys.setrecursionlimit(max(limit, 10000))
    try:
        for node in sorted(graph):
            if node not in index:
                connect(node)
    finally:
        sys.setrecursionlimit(limit)
    return sorted(result)


def _shortest_cycle(graph: Dict[str, Dict[str, Any]], members: set, start: str) -> List[str]:
    """强连通分量里经过 `start` 的一条最短的环（首尾都是 `start`）。"""
    parents: Dict[str, str] = {}
    queue = [start]
    while queue:
        node = queue.pop(0)
        for nxt in sorted(graph.get(node, {})):
            if nxt not in members:
                continue
            if nxt == start:
                path = [node]
                while path[-1] != start:
                    path.append(parents[path[-1]])
                return list(reversed(path)) + [start]
            if nxt not in parents:
                parents[nxt] = node
                queue.append(nxt)
    return [start]


def _layer_text(project: Project, key: str) -> str:
    module = project.module(key)
    layer = layer_of(project, module) if module is not None else None
    return LAYER_NAMES.get(layer, "未定层") if layer is not None else "未定层"


def check_imports(project: Project, baseline: Dict[str, Any]) -> List[str]:
    state = import_state(project)
    section = baseline.get("imports", {})
    errors: List[str] = []

    for key in state["unlayered"]:
        module = project.module(key)
        rel = module.rel if module is not None else key
        errors.append(
            f"新模块先定层：{rel} 不在层表里（tools/structure.py 的 LAYERS）。"
            "按 docs/PLAN_GUARDRAILS.md §2.1 的五层定好它在哪一层，"
            "层表要用户放行后才能改——先问用户，再在 LAYERS 里加一行。"
        )
    for key in state["missing"]:
        errors.append(
            f"层表里的 {key} 在 scripts/ 里已经没有了：把 tools/structure.py 的 LAYERS 里这一行删掉。"
        )

    allowed_up = list(section.get("upward", []))
    for key, sites in sorted(state["upward"].items()):
        if key in allowed_up:
            continue
        src, dst = key.split(" -> ")
        lines = "\n".join(f"    {site.where()}" for site in sites)
        errors.append(
            f"上行 import：{src}（{_layer_text(project, src)}）import 了 {dst}（{_layer_text(project, dst)}），"
            f"违反「只能 import 同层或下层」（函数里的延迟 import 和 if TYPE_CHECKING 里的都算）。\n{lines}\n"
            f"  改法：把 {src} 要用的东西下沉到 {_layer_text(project, src)} 或更低的模块，"
            f"或者改成由 {dst} 调 {src}、把结果当参数传下来。别往白名单里加。"
        )
    for key in allowed_up:
        if key not in state["upward"]:
            errors.append(
                _stale("imports.upward", entry_line(key, mapping=False), None, f"{key} 这条上行 import 已经没有了")
            )

    allowed_cycles = [sorted(cycle) for cycle in section.get("cycles", [])]
    graph = state["graph"]
    for cycle in state["cycles"]:
        if any(set(cycle) <= set(allowed) for allowed in allowed_cycles):
            continue
        members = set(cycle)
        grown = [allowed for allowed in allowed_cycles if set(allowed) & members]
        old_members = set().union(*map(set, grown)) if grown else set()
        extra = sorted(members - old_members)
        if not grown:
            hint, what = "", "一条最短的环"
        elif extra:
            olds = "、".join(str(allowed) for allowed in grown)
            hint, what = f"（把 {', '.join(extra)} 拉进了白名单里的旧环 {olds}）", f"经过 {extra[0]} 的一条最短的环"
        else:
            hint, what = "（把白名单里的几个旧环连成了一个）", "把旧环连起来的 import"
        if extra or not grown:
            path = _shortest_cycle(graph, members, extra[0] if extra else cycle[0])
            edges = [graph[src][dst][0] for src, dst in zip(path, path[1:])]
        else:
            home = {module: i for i, allowed in enumerate(grown) for module in allowed}
            edges = [
                sites[0]
                for src in cycle
                for dst, sites in sorted(graph[src].items())
                if dst in members and home.get(src, -1) != home.get(dst, -1)
            ]
        errors.append(
            f"导入环{hint}：{', '.join(cycle)} 互相 import（含函数里的延迟 import，不含 if TYPE_CHECKING），"
            f"违反「全图不许有环」。{what}：\n" + "\n".join(f"    {site.where()}" for site in edges) + "\n"
            "  改法：去掉其中一条（通常是上行的那条）——把共用的东西下沉到更低的层；"
            "只是注解要用的类型，挪进 if TYPE_CHECKING:。别往白名单里加。"
        )
    for allowed in allowed_cycles:
        inside = [cycle for cycle in state["cycles"] if set(cycle) <= set(allowed)]
        old = entry_line(allowed, mapping=False)
        if any(set(cycle) & set(allowed) and not set(cycle) <= set(allowed) for cycle in state["cycles"]):
            continue  # 旧环被拉大了：上面已经按新环报过，这里不再叫它「过期」
        if not inside:
            errors.append(_stale("imports.cycles", old, None, f"环 {allowed} 已经没有了"))
        elif inside != [allowed]:
            new = ",\n    ".join(entry_line(cycle, mapping=False) for cycle in inside)
            errors.append(_stale("imports.cycles", old, new, f"环 {allowed} 变小了（现在是 {inside}）"))
    return errors


def baseline_imports(project: Project) -> Dict[str, Any]:
    state = import_state(project)
    upward = sorted(state["upward"])
    return {"initial": len(upward) + len(state["cycles"]), "upward": upward, "cycles": state["cycles"]}


# ---------------------------------------------------------------------------
# 护栏二：一个状态文件只有一个写入方（PLAN_GUARDRAILS §2.2）
# ---------------------------------------------------------------------------
#
# 「写入方」= 源码里直接对这个文件调落盘原语的模块；调别的模块的函数去写不算。
# 文件一律写成相对运行根目录的路径（`state/maa/plan.json`），变化的部分写成 `<token>`。
# 认文件三种办法：路径常量拼出来的；`PATH_FUNCTIONS` 里的路径函数；都认不出就查白名单的
# `writers.write_sites`（按「模块.函数」声明它写哪些文件）。

WRITE_PRIMITIVES = frozenset({"atomic_write_json", "atomic_write_text"})
# 原语自己的实现（临时文件 + replace），不算写入方。
PRIMITIVE_IMPLS = frozenset({"maa_common.atomic_write_json", "maa_common.atomic_write_text"})

# 已知的路径函数（函数名 → 它返回的文件）。**只能在用户放行后改**。
PATH_FUNCTIONS: Dict[str, str] = {
    "_search_path": "state/maa/copilot/searches/<token>.json",
    "_preview_path": "state/maa/copilot/previews/<token>.json",
    "_cache_path": "state/maa/farming/<name>.json",
    "stage_manager_state_path": "state/maa/stage_manager.json",
    "reload_flag_path": "daemon/reload.flag",
}

# 路径常量的起点（模块, 名字）→ 相对运行根目录的路径。
PATH_SEEDS: Dict[Tuple[str, str], str] = {
    ("maa_common", "WADOS_MAA_HOME"): "",
    ("maa_common", "MAA_CONFIG_DIR"): "$MAA_CONFIG_DIR",
}

# 豁免表。**只能在用户放行后改**。
# - 锁文件：只为 flock 打开的 `*.lock`。
# - 按场次的产物 `runs/<run_id>.{json,log,progress.json,png}`、`<run_id>-report.json`：一场只有一个进程写
#   （日常的是 `maa_daily` 那个进程，抄作业的是 `maa_copilot_worker`），不算多写入方。
#   截图由设备层 `maa_playcover.capture_geometry()` 替这两个进程落盘，同样不算。
# - 运维脚本（`daemon/*.py`、`deploy.py`）：没有场次时人工跑，不进这条规则（健康报告照样列它们写什么）。
# - `TEMP_LABEL`：写进进程自己建的临时目录，不是状态文件（只能出现在 write_sites 的声明里）。
PER_RUN_FILE = "state/maa/runs/<run_id>.*"
TEMP_LABEL = "<临时目录>"
WRITER_EXEMPT_KINDS = frozenset({"daemon", "deploy"})


def _is_lock(path: str) -> bool:
    return path.endswith(".lock")


def _is_per_run(path: str) -> bool:
    if not path.startswith("state/maa/runs/"):
        return False
    name = path[len("state/maa/runs/"):]
    return "/" not in name and name.startswith("<")


class WriteSite:
    def __init__(self, module: Module, func: str, line: int, primitive: str, target: Optional[str]) -> None:
        self.module = module
        self.func = func  # 「模块.函数」里的函数部分；模块顶层是 `<module>`
        self.line = line
        self.primitive = primitive
        self.target = target  # 认出来的文件；None = 认不出

    @property
    def site_key(self) -> str:
        return f"{self.module.key}.{self.func}"

    def where(self) -> str:
        return f"{self.module.rel}:{self.line} {self.site_key}() {self.primitive}"


_Value = Tuple[str, str]  # ("path", "state/maa/x.json") / ("str", "index.lock")


class _Resolver:
    """静态地把「路径表达式」算成相对运行根目录的路径。认不出就返回 None。"""

    def __init__(self, project: Project) -> None:
        self.project = project
        self.modules = {module.key: module for module in project.scripts()}  # import 得到的
        self.aliases: Dict[str, Dict[str, Tuple[str, Optional[str]]]] = {}
        for module in project.modules():
            table: Dict[str, Tuple[str, Optional[str]]] = {}
            for node in ast.walk(module.tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        name = alias.name.split(".")[0]
                        if name in self.modules:
                            table.setdefault(alias.asname or name, (name, None))
                elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module in self.modules:
                    for alias in node.names:
                        table.setdefault(alias.asname or alias.name, (node.module, alias.name))
            self.aliases[module.key] = table
        self.constants: Dict[Tuple[str, str], _Value] = {key: ("path", value) for key, value in PATH_SEEDS.items()}
        self._solve_constants()

    def _module_assignments(self, module: Module) -> Iterator[Tuple[str, ast.expr]]:
        for node in module.tree.body:
            if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
                yield node.targets[0].id, node.value
            elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.value is not None:
                yield node.target.id, node.value

    def _solve_constants(self) -> None:
        pending = [
            (module.key, name, value)
            for module in self.project.modules()
            for name, value in self._module_assignments(module)
            if (module.key, name) not in self.constants
        ]
        changed = True
        while changed:
            changed = False
            rest = []
            for module_key, name, value in pending:
                resolved = self.value(module_key, value, {})
                if resolved is None:
                    rest.append((module_key, name, value))
                else:
                    self.constants[(module_key, name)] = resolved
                    changed = True
            pending = rest

    def _name(self, module_key: str, name: str, local: Dict[str, Optional[ast.expr]]) -> Optional[_Value]:
        if name in local:
            expr = local[name]
            if expr is None:
                return None
            inner = dict(local)
            inner[name] = None  # `x = x / "a"` 这种自指不往下追
            return self.value(module_key, expr, inner)
        if (module_key, name) in self.constants:
            return self.constants[(module_key, name)]
        target = self.aliases.get(module_key, {}).get(name)
        if target is not None and target[1] is not None:
            return self.constants.get((target[0], target[1]))
        return None

    def value(self, module_key: str, node: ast.expr, local: Dict[str, Optional[ast.expr]]) -> Optional[_Value]:
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return ("str", node.value)
        if isinstance(node, ast.Name):
            return self._name(module_key, node.id, local)
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
            target = self.aliases.get(module_key, {}).get(node.value.id)
            if target is not None and target[1] is None:
                return self.constants.get((target[0], node.attr))
            return None
        if isinstance(node, ast.JoinedStr):
            parts = []
            for piece in node.values:
                if isinstance(piece, ast.Constant) and isinstance(piece.value, str):
                    parts.append(piece.value)
                elif isinstance(piece, ast.FormattedValue):
                    parts.append(f"<{ast.unparse(piece.value)}>")
                else:
                    return None
            return ("str", "".join(parts))
        if isinstance(node, ast.BoolOp) and isinstance(node.op, ast.Or):
            # `path or LEDGER_PATH`：参数只给单测换路径用，按默认的那个文件算。
            head, last = node.values[:-1], node.values[-1]
            if all(isinstance(item, ast.Name) and item.id in local and local[item.id] is None for item in head):
                return self.value(module_key, last, local)
            return None
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
            left = self.value(module_key, node.left, local)
            right = self.value(module_key, node.right, local)
            if left is None or right is None or left[0] != "path":
                return None
            return ("path", f"{left[1]}/{right[1]}" if left[1] else right[1])
        if isinstance(node, ast.Call):
            func = node.func
            name = func.attr if isinstance(func, ast.Attribute) else func.id if isinstance(func, ast.Name) else ""
            if name in PATH_FUNCTIONS:
                return ("path", PATH_FUNCTIONS[name])
            if isinstance(func, ast.Attribute) and func.attr == "home" and isinstance(func.value, ast.Name) and func.value.id == "Path":
                return ("path", "~")
            if name in {"str", "fspath", "Path"} and len(node.args) == 1 and not node.keywords:
                inner = self.value(module_key, node.args[0], local)
                if inner is None:
                    return None
                return ("path", inner[1]) if name == "Path" else inner
            if isinstance(func, ast.Attribute) and func.attr in {"expanduser", "resolve"} and not node.args:
                return self.value(module_key, func.value, local)
        return None

    def path(self, module_key: str, node: ast.expr, local: Dict[str, Optional[ast.expr]]) -> Optional[str]:
        resolved = self.value(module_key, node, local)
        return resolved[1] if resolved is not None else None


def _local_bindings(func: ast.AST) -> Dict[str, Optional[ast.expr]]:
    """函数里只被简单赋值过一次（或几次都一样）的局部名 → 右边的表达式；别的绑定方式记 None。
    参数按默认值算（`path: Path = DEPOT_PATH`：传别的路径只是单测在换目录）；没默认值的记 None。"""
    simple: Dict[str, List[ast.expr]] = {}
    simple_targets: set = set()
    other: set = set()
    args = getattr(func, "args", None)
    if isinstance(args, ast.arguments):
        positional = args.posonlyargs + args.args
        defaults: List[Optional[ast.expr]] = [None] * (len(positional) - len(args.defaults)) + list(args.defaults)
        pairs = list(zip(positional, defaults)) + list(zip(args.kwonlyargs, args.kw_defaults))
        for arg, default in pairs:
            if default is None or (isinstance(default, ast.Constant) and default.value is None):
                other.add(arg.arg)
            else:
                simple.setdefault(arg.arg, []).append(default)
        if args.vararg:
            other.add(args.vararg.arg)
        if args.kwarg:
            other.add(args.kwarg.arg)

    def walk(node: ast.AST) -> Iterator[ast.AST]:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)):
                continue
            yield child
            yield from walk(child)

    nodes = list(walk(func))
    for node in nodes:
        if isinstance(node, ast.Assign) and all(isinstance(t, ast.Name) for t in node.targets):
            for target in node.targets:
                assert isinstance(target, ast.Name)
                simple.setdefault(target.id, []).append(node.value)
                simple_targets.add(id(target))
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.value is not None:
            simple.setdefault(node.target.id, []).append(node.value)
            simple_targets.add(id(node.target))
    for node in nodes:
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store) and id(node) not in simple_targets:
            other.add(node.id)
        elif isinstance(node, (ast.Global, ast.Nonlocal)):
            other.update(node.names)
        elif isinstance(node, ast.ExceptHandler) and node.name:
            other.add(node.name)
    local: Dict[str, Optional[ast.expr]] = {}
    for name, values in simple.items():
        dumped = {ast.dump(value) for value in values}
        local[name] = values[0] if name not in other and len(dumped) == 1 else None
    for name in other:
        local[name] = None
    return local


_OPEN_WRITE_FLAGS = frozenset({"O_WRONLY", "O_RDWR", "O_CREAT", "O_APPEND", "O_TRUNC"})


def _mode_writes(mode: Optional[ast.expr]) -> Optional[str]:
    if isinstance(mode, ast.Constant) and isinstance(mode.value, str) and set(mode.value) & set("wax+"):
        return mode.value
    return None


def _write_call(node: ast.Call) -> Optional[Tuple[str, ast.expr]]:
    """这个调用是落盘原语吗？是就返回（原语名, 目标路径表达式）。"""
    func = node.func
    name = func.attr if isinstance(func, ast.Attribute) else func.id if isinstance(func, ast.Name) else ""
    keywords = {kw.arg: kw.value for kw in node.keywords if kw.arg}
    if name in WRITE_PRIMITIVES:
        target = node.args[0] if node.args else keywords.get("path")
        return (name, target) if target is not None else None
    if isinstance(func, ast.Attribute) and name in {"write_text", "write_bytes"}:
        return (f"Path.{name}", func.value)
    if isinstance(func, ast.Name) and name == "open" and node.args:
        mode = node.args[1] if len(node.args) > 1 else keywords.get("mode")
        written = _mode_writes(mode)
        return (f'open(…, "{written}")', node.args[0]) if written else None
    if isinstance(func, ast.Attribute) and name == "open":
        if isinstance(func.value, ast.Name) and func.value.id == "os":
            flags = node.args[1] if len(node.args) > 1 else keywords.get("flags")
            used = {sub.attr for sub in ast.walk(flags) if isinstance(sub, ast.Attribute)} if flags is not None else set()
            if used & _OPEN_WRITE_FLAGS and node.args:
                return ("os.open", node.args[0])
            return None
        mode = node.args[0] if node.args else keywords.get("mode")
        written = _mode_writes(mode)
        return (f'Path.open("{written}")', func.value) if written else None
    return None


def write_sites(project: Project, modules: Optional[List[Module]] = None) -> List[WriteSite]:
    """`scripts/`（默认）里每一处落盘原语调用，能认出文件的带上文件。"""

    def compute(targets: List[Module]) -> List[WriteSite]:
        resolver = _Resolver(project)
        sites: List[WriteSite] = []
        for module in targets:
            owners = enclosing_functions(module.tree)
            bindings: Dict[str, Dict[str, Optional[ast.expr]]] = {
                name: _local_bindings(func) for name, func in iter_functions(module.tree)
            }
            for node in ast.walk(module.tree):
                if not isinstance(node, ast.Call):
                    continue
                found = _write_call(node)
                if found is None:
                    continue
                func = owners.get(id(node), "<module>")
                if f"{module.key}.{func}" in PRIMITIVE_IMPLS:
                    continue
                primitive, expr = found
                target = resolver.path(module.key, expr, bindings.get(func, {}))
                sites.append(WriteSite(module, func, node.lineno, primitive, target))
        return sorted(sites, key=lambda s: (s.module.rel, s.line))

    if modules is not None:
        return compute(modules)
    return project.cached("write_sites", lambda: compute(project.scripts()))


def writer_state(project: Project, declared: Dict[str, List[str]]) -> Dict[str, Any]:
    """现状：`files` 文件 → {模块: [写入点]}；`undeclared` 认不出、也没在 write_sites 里声明的写入点；
    `stale_declared` 声明了、但那个函数里已经没有认不出的写入点的条目。"""
    files: Dict[str, Dict[str, List[str]]] = {}
    undeclared: List[WriteSite] = []
    used_declared: set = set()
    for site in write_sites(project):
        if site.target is not None:
            targets = [site.target]
        elif site.site_key in declared:
            value = declared[site.site_key]
            targets = [t for t in value if isinstance(t, str) and t != "?"] if isinstance(value, list) else []
            used_declared.add(site.site_key)
        else:
            undeclared.append(site)
            continue
        for target in targets:
            if _is_lock(target) or target == TEMP_LABEL:
                continue
            key = PER_RUN_FILE if _is_per_run(target) else target
            files.setdefault(key, {}).setdefault(site.module.key, []).append(site.where() + f" → {target}")
    multi: Dict[str, List[str]] = {}
    for path, writers in files.items():
        names = sorted(writers)
        if path != PER_RUN_FILE and len(names) > 1:
            multi[path] = names
    return {
        "files": files,
        "multi": multi,
        "undeclared": undeclared,
        "stale_declared": sorted(set(declared) - used_declared),
    }


def check_writers(project: Project, baseline: Dict[str, Any]) -> List[str]:
    section = baseline.get("writers", {})
    declared: Dict[str, List[str]] = section.get("write_sites", {})
    allowed: Dict[str, List[str]] = section.get("files", {})
    state = writer_state(project, declared)
    errors: List[str] = []

    for key, files in sorted(declared.items()):
        if not isinstance(files, list) or not files or not all(isinstance(f, str) and f and f != "?" for f in files):
            errors.append(
                f"{BASELINE_REL} 的 writers.write_sites 里 {key} 没写清文件：值要是文件列表，"
                f"比如 {entry_line(key, ['state/maa/<文件>.json'], mapping=True)}"
            )
    for site in state["undeclared"]:
        errors.append(
            f"登记这个写入点写的是哪个文件：{site.where()} 的目标认不出来"
            "（不是路径常量拼的，也不是 tools/structure.py 的 PATH_FUNCTIONS 里的路径函数）。\n"
            f"  在 {BASELINE_REL} 的 writers.write_sites 里加一行（文件写成相对运行根目录的路径，变化的部分写成 <名字>；"
            f"只写进自己建的临时目录写 {json.dumps(TEMP_LABEL, ensure_ascii=False)}）：\n"
            f"    {entry_line(site.site_key, ['state/maa/<文件>.json'], mapping=True)}\n"
            "  或者直接传路径常量（比如 PLAN_PATH），分析器就能自己认出来。"
        )
    for key in state["stale_declared"]:
        errors.append(
            _stale(
                "writers.write_sites",
                entry_line(key, declared[key], mapping=True),
                None,
                f"{key} 里已经没有认不出目标的写入点了（函数没了、改了名，或者改成直接传路径常量）",
            )
        )

    for path, names in sorted(state["multi"].items()):
        old = allowed.get(path)
        if old is not None and set(names) <= set(old):
            continue
        detail = "\n".join(
            f"    {line}" for name in names for line in state["files"][path][name]
        )
        listed = f"白名单里是 {', '.join(old)}，新增了 {', '.join(sorted(set(names) - set(old)))}" if old else ", ".join(names)
        errors.append(
            f"多写入方：{path} 现在有 {len(names)} 个模块直接写（{listed}），"
            f"违反「一个状态文件只许一个模块写」。\n{detail}\n"
            "  改法：别在新模块里直接落盘，改调已有写入方模块里写这个文件的那个函数（读改写只在一处）；"
            "没有合适的函数就在原写入方里加一个。别往白名单里加。"
        )
    for path, old in sorted(allowed.items()):
        now = state["multi"].get(path)
        if now is not None and not set(now) <= set(old):
            continue  # 上面已经按新增写入方报过
        old_line = entry_line(path, old, mapping=True)
        if now is None:
            current = sorted(state["files"].get(path, {}))
            errors.append(
                _stale("writers.files", old_line, None, f"{path} 现在只剩 {', '.join(current) or '没有模块'} 写，不再是多写入方")
            )
        elif now != sorted(old):
            errors.append(
                _stale("writers.files", old_line, entry_line(path, now, mapping=True), f"{path} 的写入方少了")
            )
    return errors


def baseline_writers(project: Project, previous: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    declared = dict((previous or {}).get("writers", {}).get("write_sites", {}))
    state = writer_state(project, declared)
    for key in state["stale_declared"]:
        declared.pop(key, None)
    for site in state["undeclared"]:
        declared.setdefault(site.site_key, ["?"])
    state = writer_state(project, declared)
    return {
        "initial": len(state["multi"]),
        "files": dict(sorted(state["multi"].items())),
        "write_sites": dict(sorted(declared.items())),
    }


def ops_writes(project: Project) -> List[WriteSite]:
    """运维脚本（豁免，不进单写入规则）写的东西，给健康报告列出来。"""
    return write_sites(project, [module for module in project.modules() if module.kind in WRITER_EXEMPT_KINDS])


# ---------------------------------------------------------------------------
# 护栏三：§8 每条不变量都要写明一个真实存在的测试（PLAN_GUARDRAILS §2.3）
# ---------------------------------------------------------------------------
#
# 数据源就是 DEV_GUIDE §8 的表（不另外给测试打标记）：「落点」一栏里反引号包着、长得像测试的名字
# （`test_*`、`*Tests`、`tests/test_*.py`）必须在 tests/ 里真实存在；每条未退役的至少写明一个。

INVARIANTS_DOC = "docs/DEV_GUIDE.md"
INVARIANTS_HEADING = "## 8."
_RETIRED_RE = re.compile(r"切线后退役（[^）]*编号不复用）")
_TICK_RE = re.compile(r"`([^`]+)`")
_TEST_FILE_RE = re.compile(r"^(?:tests/)?(test_\w+\.py)$")
_TEST_FUNC_RE = re.compile(r"^test_\w+$")
_TEST_CLASS_RE = re.compile(r"^\w+Tests$")


class Invariant:
    def __init__(self, number: str, text: str, landing: str, line: int) -> None:
        self.number = number
        self.text = text
        self.landing = landing
        self.line = line

    @property
    def retired(self) -> bool:
        return bool(_RETIRED_RE.search(self.text)) and "保留" not in self.text

    def test_names(self) -> List[str]:
        names = []
        for raw in _TICK_RE.findall(self.landing):
            name = raw.strip()
            if name.endswith("()"):
                name = name[:-2]
            if _TEST_FILE_RE.match(name) or _TEST_FUNC_RE.match(name) or _TEST_CLASS_RE.match(name):
                names.append(name)
        return names


def invariants(project: Project) -> List[Invariant]:
    def compute() -> List[Invariant]:
        doc = project.root / INVARIANTS_DOC
        rows: List[Invariant] = []
        inside = False
        for number, line in enumerate(doc.read_text(encoding="utf-8").splitlines(), start=1):
            if line.startswith("## "):
                inside = line.startswith(INVARIANTS_HEADING)
                continue
            if not inside or not line.startswith("|"):
                continue
            cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
            if len(cells) < 3 or cells[0] == "#" or not cells[0] or set(cells[0]) <= set("-: "):
                continue
            rows.append(Invariant(cells[0], cells[1], cells[2], number))
        return rows

    return project.cached("invariants", compute)


def known_tests(project: Project) -> Dict[str, set]:
    """tests/ 里真实存在的测试文件、类、函数（含方法）。"""

    def compute() -> Dict[str, set]:
        files, classes, funcs = set(), set(), set()
        for path in sorted((project.root / "tests").glob("*.py")):
            files.add(path.name)
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for node in ast.walk(tree):
                if isinstance(node, ast.ClassDef):
                    classes.add(node.name)
                elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    funcs.add(node.name)
        return {"files": files, "classes": classes, "funcs": funcs}

    return project.cached("known_tests", compute)


def _test_exists(inventory: Dict[str, set], name: str) -> bool:
    match = _TEST_FILE_RE.match(name)
    if match:
        return match.group(1) in inventory["files"]
    if _TEST_CLASS_RE.match(name):
        return name in inventory["classes"]
    return name in inventory["funcs"]


def invariant_state(project: Project) -> Dict[str, Any]:
    rows = invariants(project)
    inventory = known_tests(project)
    seen: Dict[str, Invariant] = {}
    duplicates: List[Tuple[Invariant, Invariant]] = []
    dangling: List[Tuple[Invariant, str]] = []
    missing: List[Invariant] = []
    for row in rows:
        if row.number in seen:
            duplicates.append((seen[row.number], row))
        else:
            seen[row.number] = row
        if row.retired:
            continue
        names = row.test_names()
        real = [name for name in names if _test_exists(inventory, name)]
        dangling.extend((row, name) for name in names if name not in real)
        if not real:
            missing.append(row)
    return {"rows": rows, "duplicates": duplicates, "dangling": dangling, "missing": missing}


def check_invariants(project: Project, baseline: Dict[str, Any]) -> List[str]:
    state = invariant_state(project)
    allowed = [str(item) for item in baseline.get("invariants", {}).get("missing_tests", [])]
    doc = INVARIANTS_DOC
    errors: List[str] = []
    if not state["rows"]:
        errors.append(f"{doc} 里找不到 §8 的不变量表（标题以「{INVARIANTS_HEADING}」开头、表格行以 | 开头）：解析器和文档对不上了。")
    for first, again in state["duplicates"]:
        errors.append(
            f"不变量编号重复：#{again.number} 在 {doc}:{first.line} 和 {doc}:{again.line} 各出现一次。"
            "编号固定、删掉的不复用：新条目换一个没用过的编号。"
        )
    for row, name in state["dangling"]:
        errors.append(
            f"不变量 #{row.number}（{doc}:{row.line}）的落点写了 `{name}`，但 tests/ 里没有这个"
            f"{'文件' if name.endswith('.py') else '类' if name.endswith('Tests') else '测试函数'}。"
            "测试改了名或删了：把落点改成现在的名字；真没有了就补一个测试。"
        )
    missing_numbers = [row.number for row in state["missing"]]
    for row in state["missing"]:
        if row.number in allowed:
            continue
        errors.append(
            f"不变量 #{row.number}（{doc}:{row.line}）没写明一个真实存在的测试。"
            "在「落点」一栏用反引号写上守它的测试（`test_*` 函数、`*Tests` 类或 `tests/test_*.py` 文件）；"
            "还没有测试就先补一个。别往白名单里加。"
        )
    for number in allowed:
        if number not in missing_numbers:
            errors.append(
                _stale(
                    "invariants.missing_tests",
                    entry_line(number, mapping=False),
                    None,
                    f"不变量 #{number} 已经写明了真实存在的测试（或者这一条退役/删掉了）",
                )
            )
    return errors


def baseline_invariants(project: Project, previous: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    missing = [row.number for row in invariant_state(project)["missing"]]
    return {"initial": len(missing), "missing_tests": missing}


# ---------------------------------------------------------------------------
# 护栏四：函数复杂度和行数只降不升（PLAN_GUARDRAILS §2.4）
# ---------------------------------------------------------------------------
#
# 按函数算（方法记成 `类.方法`），嵌套函数单独算、不计入外层。范围 scripts/、daemon/、deploy.py。
# - 圈复杂度：1 + if / for / while / except / 三元 / assert / 推导式的 for 和 if / match 分支
#   / 布尔运算多出来的操作数。
# - 行数：`def` 那一行到函数最后一行。

COMPLEXITY_LIMIT = 15
LINES_LIMIT = 100
_MATCH_CASE = getattr(ast, "match_case", None)


def cyclomatic(func: ast.AST) -> int:
    total = 1

    def walk(node: ast.AST) -> None:
        nonlocal total
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                continue  # 嵌套函数 / 类里的方法单独算
            if isinstance(child, (ast.If, ast.For, ast.AsyncFor, ast.While, ast.IfExp, ast.Assert, ast.ExceptHandler)):
                total += 1
            elif isinstance(child, ast.comprehension):
                total += 1 + len(child.ifs)
            elif isinstance(child, ast.BoolOp):
                total += len(child.values) - 1
            elif _MATCH_CASE is not None and isinstance(child, _MATCH_CASE):
                total += 1
            walk(child)

    walk(func)
    return total


def function_lines(func: ast.AST) -> int:
    return int(getattr(func, "end_lineno", 0) or 0) - int(getattr(func, "lineno", 0)) + 1


class FunctionMetric:
    def __init__(self, module: Module, name: str, node: ast.AST) -> None:
        self.module = module
        self.name = f"{module.key}.{name}"
        self.line = int(getattr(node, "lineno", 0))
        self.complexity = cyclomatic(node)
        self.lines = function_lines(node)

    @property
    def over(self) -> bool:
        return self.complexity > COMPLEXITY_LIMIT or self.lines > LINES_LIMIT

    def entry(self) -> Dict[str, int]:
        return {"complexity": self.complexity, "lines": self.lines}

    def where(self) -> str:
        return f"{self.module.rel}:{self.line} {self.name}"


def function_metrics(project: Project) -> Dict[str, FunctionMetric]:
    def compute() -> Dict[str, FunctionMetric]:
        metrics: Dict[str, FunctionMetric] = {}
        for module in project.modules():
            for name, node in iter_functions(module.tree):
                metric = FunctionMetric(module, name, node)
                metrics[metric.name] = metric
        return metrics

    return project.cached("function_metrics", compute)


def check_complexity(project: Project, baseline: Dict[str, Any]) -> List[str]:
    section = baseline.get("complexity", {})
    allowed: Dict[str, Dict[str, int]] = section.get("functions", {})
    moved: Dict[str, str] = section.get("moved", {})
    metrics = function_metrics(project)
    errors: List[str] = []
    gone = sorted(name for name in allowed if name not in metrics)
    limits = f"上限：圈复杂度 {COMPLEXITY_LIMIT}、行数 {LINES_LIMIT}"

    for name, metric in sorted(metrics.items()):
        entry = allowed.get(name)
        if entry is None:
            if not metric.over:
                continue
            hint = ""
            if gone:
                hint = (
                    f"\n  如果它是白名单里 {', '.join(gone)} 改名或搬过来的：把白名单 complexity.functions 里旧名那一行改成"
                    f"\n    {entry_line(name, metric.entry(), mapping=True)}"
                    f"\n  并在 complexity.moved 里写 {entry_line('旧名', name, mapping=True)}（新值不许超过旧条目）。"
                )
            errors.append(
                f"函数太复杂：{metric.where()} 圈复杂度 {metric.complexity}、行数 {metric.lines}（{limits}）。\n"
                "  改法：把独立的几步拆成小函数（嵌套函数单独算，不计入外层），或者用查表代替一串 if。"
                f"别往白名单里加。{hint}"
            )
            continue
        old_c, old_l = int(entry.get("complexity", 0)), int(entry.get("lines", 0))
        old_line = entry_line(name, entry, mapping=True)
        if metric.complexity > old_c or metric.lines > old_l:
            errors.append(
                f"复杂度只降不升：{metric.where()} 登记的是圈复杂度 {old_c}、行数 {old_l}，"
                f"现在是 {metric.complexity}、{metric.lines}。\n"
                "  改法：这次改动别让它变大——新逻辑放进新的小函数里调用；顺手拆一块更好。别把登记值改大。"
            )
        elif not metric.over:
            errors.append(_stale("complexity.functions", old_line, None, f"{name} 已经降到阈值以内（{limits}）"))
        elif metric.complexity < old_c or metric.lines < old_l:
            errors.append(
                _stale(
                    "complexity.functions",
                    old_line,
                    entry_line(name, metric.entry(), mapping=True),
                    f"{name} 变小了（圈复杂度 {old_c} → {metric.complexity}、行数 {old_l} → {metric.lines}）",
                )
            )
    for name in gone:
        errors.append(
            _stale(
                "complexity.functions",
                entry_line(name, allowed[name], mapping=True),
                None,
                f"{name} 已经没有了（删了、改了名或搬了模块；改名的话按新函数的报错把这一行换成新名字）",
            )
        )
    for old, new in sorted(moved.items()):
        if new not in allowed:
            errors.append(
                _stale(
                    "complexity.moved",
                    entry_line(old, new, mapping=True),
                    None,
                    f"新名字 {new} 不在 complexity.functions 里（已经降到阈值以内或又改了名）",
                )
            )
    return errors


def baseline_complexity(project: Project, previous: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    over = {name: metric.entry() for name, metric in sorted(function_metrics(project).items()) if metric.over}
    moved = dict((previous or {}).get("complexity", {}).get("moved", {}))
    moved = {old: new for old, new in moved.items() if new in over}
    return {"initial": len(over), "functions": over, "moved": moved}


# ---------------------------------------------------------------------------
# 白名单不许比 main 多（PLAN_GUARDRAILS §1「只减不增怎么保证」）
# ---------------------------------------------------------------------------
#
# `writers.write_sites` 是声明不是违规，可以增加，不比；`complexity.moved` 只用来认改名。


def load_main_baseline(root: Path = ROOT, ref: str = MAIN_REF) -> Tuple[Optional[Dict[str, Any]], str]:
    """`git show main:maa-remote/tests/structure_baseline.json`。拿不到就返回 (None, 原因)。"""
    try:
        proc = subprocess.run(
            ["git", "-C", str(root), "show", f"{ref}:./{BASELINE_REL}"],
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return None, f"跑不了 git（{type(exc).__name__}: {exc}）"
    if proc.returncode != 0:
        reason = (proc.stderr or proc.stdout).strip().splitlines()
        return None, f"git show {ref}:./{BASELINE_REL} 失败（不在仓库里、浅克隆没有 {ref}，或者 {ref} 上还没有这个文件）：{reason[0] if reason else proc.returncode}"
    try:
        data = json.loads(proc.stdout)
    except ValueError as exc:
        return None, f"{ref} 上的 {BASELINE_REL} 不是合法 JSON：{exc}"
    if not isinstance(data, dict):
        return None, f"{ref} 上的 {BASELINE_REL} 不是对象"
    return data, ""


def _grown(where: str, line: str, why: str) -> str:
    return (
        f"白名单比 {MAIN_REF} 多（{BASELINE_REL} 的 {where}）：{why}。\n"
        f"    {line}\n"
        "  白名单只减不增：别加条目、别把数值改大——把这一行恢复成 main 上的样子，改代码消掉这处违规。"
        "确实要放宽，先问用户。"
    )


def baseline_growth(current: Dict[str, Any], main: Dict[str, Any]) -> List[str]:
    """当前白名单比 main 上的多出来的条目、变大的数值。"""
    errors: List[str] = []
    cur_imports, main_imports = current.get("imports", {}), main.get("imports", {})
    main_up = set(main_imports.get("upward", []))
    for key in cur_imports.get("upward", []):
        if key not in main_up:
            errors.append(_grown("imports.upward", entry_line(key, mapping=False), f"上行 import {key} 是 main 上没有的"))
    main_cycles = [set(cycle) for cycle in main_imports.get("cycles", [])]
    for cycle in cur_imports.get("cycles", []):
        if not any(set(cycle) <= allowed for allowed in main_cycles):
            errors.append(_grown("imports.cycles", entry_line(cycle, mapping=False), f"环 {cycle} 不是 main 上任何一个环的子集"))

    main_files = main.get("writers", {}).get("files", {})
    for path, writers in current.get("writers", {}).get("files", {}).items():
        before = main_files.get(path)
        if before is None:
            errors.append(_grown("writers.files", entry_line(path, writers, mapping=True), f"{path} 在 main 上不是多写入方"))
        elif not set(writers) <= set(before):
            extra = sorted(set(writers) - set(before))
            errors.append(
                _grown("writers.files", entry_line(path, writers, mapping=True), f"{path} 多了写入方 {', '.join(extra)}（main：{before}）")
            )

    main_missing = {str(item) for item in main.get("invariants", {}).get("missing_tests", [])}
    for number in current.get("invariants", {}).get("missing_tests", []):
        if str(number) not in main_missing:
            errors.append(
                _grown("invariants.missing_tests", entry_line(number, mapping=False), f"不变量 #{number} 在 main 上不缺测试")
            )

    cur_cx = current.get("complexity", {})
    main_funcs = main.get("complexity", {}).get("functions", {})
    renamed = {new: old for old, new in cur_cx.get("moved", {}).items()}
    for name, entry in cur_cx.get("functions", {}).items():
        line = entry_line(name, entry, mapping=True)
        source = name if name in main_funcs else renamed.get(name)
        before = main_funcs.get(source) if source else None
        if before is None:
            errors.append(
                _grown(
                    "complexity.functions",
                    line,
                    f"{name} 在 main 上不在白名单里（改名或搬模块要在 complexity.moved 里写「旧名 → 新名」）",
                )
            )
            continue
        bigger = [
            f"{key} {before.get(key)} → {entry.get(key)}"
            for key in ("complexity", "lines")
            if int(entry.get(key, 0)) > int(before.get(key, 0))
        ]
        if bigger:
            label = f"{name} " if source == name else f"{name}（从 main 的 {source} 搬来）"
            errors.append(_grown("complexity.functions", line, f"{label}的登记值比 main 大：{'，'.join(bigger)}"))
    return errors


# ---------------------------------------------------------------------------
# 命令行（只读）
# ---------------------------------------------------------------------------

CHECKS = {
    "imports": check_imports,
    "writers": check_writers,
    "invariants": check_invariants,
    "complexity": check_complexity,
}
BUILDERS = {
    "imports": lambda project, previous: baseline_imports(project),
    "writers": baseline_writers,
    "invariants": baseline_invariants,
    "complexity": baseline_complexity,
}


def build_baseline(project: Project, previous: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """按现状算出的白名单。`initial` 沿用 `previous` 里的（装的那天的数，给健康报告算进度）。"""
    data: Dict[str, Any] = {"说明": BASELINE_NOTE}
    for name, builder in BUILDERS.items():
        section = builder(project, previous)
        if previous and isinstance(previous.get(name), dict) and "initial" in previous[name]:
            section["initial"] = previous[name]["initial"]
        data[name] = section
    return data


BASELINE_NOTE = (
    "结构护栏白名单（docs/PLAN_GUARDRAILS.md，单测 tests/test_structure.py）。只减不增："
    "修好一处就删掉对应那一行，单测会给出改好的那一行；不许比 main 上的多。initial 是装的那天的条数。"
)


def all_errors(project: Project, baseline: Dict[str, Any]) -> Dict[str, List[str]]:
    return {name: check(project, baseline) for name, check in CHECKS.items()}


def _iter_lines(errors: Dict[str, List[str]]) -> Iterable[str]:
    for name, items in errors.items():
        yield f"== {name}：{len(items)} 处 =="
        for item in items:
            yield item


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="结构护栏：按现状和白名单比（只读）")
    parser.add_argument("--root", default=str(ROOT))
    parser.add_argument("--baseline", action="store_true", help="把按现状算出的白名单打到标准输出")
    args = parser.parse_args(argv)
    project = Project(Path(args.root))
    previous: Optional[Dict[str, Any]] = None
    try:
        previous = load_baseline(project.root)
    except (OSError, ValueError):
        previous = None
    if args.baseline:
        sys.stdout.write(dump_baseline(build_baseline(project, previous)))
        return 0
    errors = all_errors(project, previous or {})
    main_baseline, reason = load_main_baseline(project.root)
    if main_baseline is None:
        print(f"（不和 {MAIN_REF} 比：{reason}）")
    else:
        errors["main"] = baseline_growth(previous or {}, main_baseline)
    for line in _iter_lines(errors):
        print(line)
    return 1 if any(errors.values()) else 0


if __name__ == "__main__":
    raise SystemExit(main())
