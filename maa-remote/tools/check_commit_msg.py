#!/usr/bin/env python3
"""校验 commit message（与 AGENTS.md 的 Commit message 规则一致）。

用法：
  python3 tools/check_commit_msg.py <commit-msg-file>
  python3 tools/check_commit_msg.py --message "fix: 一句话说明"
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

ALLOWED_TYPES = ("feat", "fix", "refactor", "test", "docs", "ci", "chore")
SUBJECT_RE = re.compile(rf"^({'|'.join(ALLOWED_TYPES)}): (\S.*)$")
FORBIDDEN_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("Co-Authored-By", re.compile(r"(?im)^Co-Authored-By:")),
    ("Claude-Session", re.compile(r"(?im)^Claude-Session:")),
    ("claude.ai session link", re.compile(r"https?://claude\.ai/code/session_")),
    ("Generated with Claude Code", re.compile(r"(?i)Generated with Claude Code")),
)


def validate_commit_message(text: str) -> list[str]:
    """返回违规列表；空列表表示通过。"""
    lines = [line for line in text.splitlines() if not line.startswith("#")]
    while lines and not lines[0].strip():
        lines.pop(0)
    if not lines:
        return ["commit message 不能为空"]
    subject = lines[0].rstrip()
    errors: list[str] = []
    if subject.startswith(("Merge ", "Revert ")):
        pass
    else:
        if not SUBJECT_RE.match(subject):
            types = " / ".join(ALLOWED_TYPES)
            errors.append(
                f"标题格式不对：{subject!r}（必须是 `<type>: <简短中文>`，type 只用 {types}，冒号后空一格）"
            )
        if subject.endswith(("。", ".")):
            errors.append(f"标题末尾不要加句号：{subject!r}")
    body = "\n".join(lines)
    for label, pattern in FORBIDDEN_PATTERNS:
        if pattern.search(body):
            errors.append(f"commit message 不许包含 {label}")
    return errors


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="校验 commit message 格式")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("path", nargs="?", help="git commit-msg 钩子传入的消息文件路径")
    group.add_argument("--message", help="直接传入 commit message 文本")
    args = parser.parse_args(argv)
    text = args.message if args.message is not None else Path(args.path).read_text(encoding="utf-8")
    errors = validate_commit_message(text)
    if errors:
        for err in errors:
            print(err, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
