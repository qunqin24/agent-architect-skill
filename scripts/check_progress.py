#!/usr/bin/env python3
"""Validate an .agent-kernel-progress.md ledger against Hard Gate rules.

Checks:
  1. Engineering tier is explicitly declared and one of: Lite, Standard, Production.
  2. Module table rows have valid statuses in: pending, in_progress, done, blocked, skipped.
  3. Every row with status `done` has non-empty, non-placeholder test/verification evidence.
  4. At most one module is `in_progress` at any time (sequential Hard Gate rule).

Usage:
    scripts/check_progress.py path/to/.agent-kernel-progress.md
    scripts/check_progress.py --sample
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

VALID_TIERS = ("Lite", "Standard", "Production")
VALID_STATUSES = ("pending", "in_progress", "done", "blocked", "skipped")

PLACEHOLDER_VALUES = {
    "",
    "-",
    "--",
    "---",
    "—",
    "–",
    "tbd",
    "todo",
    "n/a",
    "na",
    "none",
    "null",
    "pending",
    "无",
    "待定",
    "待补充",
    "暂无",
}

TIER_LINE_RE = re.compile(
    r"^\s*(?:[-*]\s*)?(?:\*\*)?(?:工程等级|Engineering\s*Tier|Tier)(?:\*\*)?\s*[:：]\s*(.+?)\s*$",
    re.IGNORECASE,
)
FENCE_OPEN_RE = re.compile(r"^\s*(`{3,}|~{3,})")
SEPARATOR_CELL_RE = re.compile(r"^:?-{2,}:?$")


def clean_cell(raw: str) -> str:
    """Strip whitespace and simple inline Markdown emphasis/code wrappers."""
    text = raw.strip()
    if len(text) >= 2 and text[0] == "`" and text[-1] == "`":
        text = text[1:-1].strip()
    if len(text) >= 4 and (
        (text.startswith("**") and text.endswith("**"))
        or (text.startswith("__") and text.endswith("__"))
    ):
        text = text[2:-2].strip()
    if len(text) >= 2 and text[0] == "`" and text[-1] == "`":
        text = text[1:-1].strip()
    return text.strip()


def split_table_row(line: str) -> list[str]:
    stripped = line.strip()
    if stripped.startswith("|"):
        stripped = stripped[1:]
    if stripped.endswith("|"):
        stripped = stripped[:-1]
    return [cell.strip() for cell in stripped.split("|")]


def is_separator_row(cells: list[str]) -> bool:
    return bool(cells) and all(SEPARATOR_CELL_RE.match(c.strip()) for c in cells)


def is_placeholder(value: str) -> bool:
    cleaned = clean_cell(value)
    if not cleaned:
        return True
    lower = cleaned.lower()
    if lower in PLACEHOLDER_VALUES:
        return True
    if re.fullmatch(r"[-—–_.?\s]+", cleaned):
        return True
    if re.fullmatch(r"(?:tbd|todo|n/a|na|none|null|待定|待补充|暂无|无)\W*", lower):
        return True
    return False


def parse_progress_document(content: str) -> tuple[str | None, list[dict[str, str]], list[str]]:
    """Parse engineering tier and module table rows outside fenced code blocks."""
    tier: str | None = None
    errors: list[str] = []
    lines = content.splitlines()

    in_fence = False
    fence_char = ""
    fence_len = 0
    non_fence_lines: list[tuple[int, str]] = []

    for lineno, line in enumerate(lines, start=1):
        if not in_fence:
            m_open = FENCE_OPEN_RE.match(line)
            if m_open:
                in_fence = True
                fence_char = m_open.group(1)[0]
                fence_len = len(m_open.group(1))
                continue
        else:
            stripped = line.lstrip()
            if (
                stripped.startswith(fence_char * fence_len)
                and stripped.strip() == fence_char * len(stripped.strip())
            ):
                in_fence = False
            continue
        non_fence_lines.append((lineno, line))

    for _lineno, line in non_fence_lines:
        m_tier = TIER_LINE_RE.match(line)
        if m_tier:
            tier = clean_cell(m_tier.group(1))
            break

    # Locate the module progress table
    rows: list[dict[str, str]] = []
    idx = 0
    found_table = False

    while idx < len(non_fence_lines):
        lineno, line = non_fence_lines[idx]
        if "|" in line and idx + 1 < len(non_fence_lines):
            header_cells = split_table_row(line)
            sep_cells = split_table_row(non_fence_lines[idx + 1][1])
            if len(header_cells) >= 2 and is_separator_row(sep_cells):
                lower_headers = [clean_cell(h).lower() for h in header_cells]
                mod_col = None
                status_col = None
                evidence_cols: list[int] = []

                for c_idx, h in enumerate(lower_headers):
                    if mod_col is None and any(k in h for k in ("模块", "module")):
                        mod_col = c_idx
                    elif status_col is None and any(k in h for k in ("状态", "status")):
                        status_col = c_idx
                    elif any(
                        k in h
                        for k in (
                            "测试",
                            "验证",
                            "摘要",
                            "证据",
                            "退出码",
                            "test",
                            "verif",
                            "evidence",
                            "summary",
                            "result",
                            "command",
                        )
                    ):
                        evidence_cols.append(c_idx)

                if mod_col is not None and status_col is not None:
                    found_table = True
                    # Fallback evidence columns: any column after status except pure artifact/file column
                    if not evidence_cols:
                        evidence_cols = [
                            c_idx
                            for c_idx in range(len(header_cells))
                            if c_idx not in (mod_col, status_col)
                        ]
                        if len(evidence_cols) > 1:
                            evidence_cols = evidence_cols[-1:]

                    row_idx = idx + 2
                    while row_idx < len(non_fence_lines):
                        r_lineno, r_line = non_fence_lines[row_idx]
                        if "|" not in r_line or not r_line.strip():
                            break
                        cells = split_table_row(r_line)
                        if is_separator_row(cells):
                            row_idx += 1
                            continue
                        # Pad short rows safely
                        while len(cells) < len(header_cells):
                            cells.append("")
                        mod_val = clean_cell(cells[mod_col])
                        status_val = clean_cell(cells[status_col])
                        ev_values = [cells[c] for c in evidence_cols if c < len(cells)]
                        rows.append(
                            {
                                "line": str(r_lineno),
                                "module": mod_val,
                                "status": status_val,
                                "evidence_cells": "\x1f".join(ev_values),
                            }
                        )
                        row_idx += 1
                    break
        idx += 1

    if not found_table:
        errors.append("Missing module progress table with Module/模块 and Status/状态 columns.")

    return tier, rows, errors


def validate_progress_text(content: str) -> list[str]:
    """Validate progress ledger markdown text; returns a list of error strings."""
    tier, rows, errors = parse_progress_document(content)

    # Rule 1: Engineering tier declared and valid
    if tier is None:
        errors.append(
            "Engineering tier not declared (expected e.g. '- 工程等级：Standard' or '- Engineering Tier: Lite')."
        )
    elif tier not in VALID_TIERS:
        errors.append(
            f"Invalid engineering tier {tier!r}; must be one of {list(VALID_TIERS)}."
        )

    if not rows:
        if not any("Missing module progress table" in e for e in errors):
            errors.append("Module progress table contains no module rows.")
        return errors

    # Rule 2, 3, 4
    in_progress_modules: list[str] = []

    for row in rows:
        line_no = row["line"]
        module = row["module"] or f"<row line {line_no}>"
        status = row["status"]

        if status not in VALID_STATUSES:
            errors.append(
                f"Line {line_no} ({module}): invalid status {status!r}; "
                f"allowed: {', '.join(VALID_STATUSES)}."
            )
            continue

        if status == "in_progress":
            in_progress_modules.append(f"{module} (line {line_no})")

        if status == "done":
            ev_cells = (
                row["evidence_cells"].split("\x1f")
                if row["evidence_cells"]
                else []
            )
            if not ev_cells:
                errors.append(
                    f"Line {line_no} ({module}): status is 'done' but no test/verification evidence column found."
                )
            else:
                bad_cells = [c for c in ev_cells if is_placeholder(c)]
                if bad_cells:
                    errors.append(
                        f"Line {line_no} ({module}): status is 'done' but test/verification evidence is empty or placeholder ({bad_cells!r})."
                    )

    if len(in_progress_modules) > 1:
        errors.append(
            "Hard Gate sequential violation: more than one module is 'in_progress' at the same time: "
            + ", ".join(in_progress_modules)
        )

    return errors


def build_sample_docs() -> list[tuple[str, bool, str]]:
    """Return (sample_name, expect_valid, markdown_content) self-test cases."""
    return [
        (
            "valid_standard_zh",
            True,
            """# Agent Kernel 施工进度

- 工程等级：Standard
- 产品形态：Coding Agent
- 目标语言与模型档位：Python / 已启用轻量小模型兜底
- 选中扩展模块：09, 10
- 当前活动模块：02

| 模块 | 状态 | 产出文件 | 最近测试命令 | 通过摘要（含退出码/提交或版本） |
| --- | --- | --- | --- | --- |
| 01 数据模型与存储 | done | src/store/models.py | pytest tests/test_01_store.py | 14/14 passed, exit 0, rev a1b2c3d |
| 02 主循环与控制流 | in_progress | src/loop.py | - | - |
| 03 上下文与压缩 | pending | - | - | - |
| 08 多 Agent 编排 | skipped | - | - | - |
""",
        ),
        (
            "valid_lite_en",
            True,
            """# Agent Kernel Progress

- **Engineering Tier**: `Lite`
- Product Form: Local CLI Assistant

| Module | Status | Artifacts | Test Command | Verification Summary |
| --- | --- | --- | --- | --- |
| 01 Data Model | skipped | - | - | - |
| 02 Core Loop | done | src/loop.py | pytest tests/test_loop.py | 8/8 passed, exit 0 |
| 04 Core Permissions | done | src/perm.py | pytest tests/test_perm.py | 10/10 passed, exit 0 |
| 07 Core Mock Suite | blocked | tests/test_suite.py | pytest tests/test_suite.py | 1 failing: timeout test |
""",
        ),
        (
            "valid_production_all_done",
            True,
            """# Agent Kernel 施工进度

- 工程等级：Production

| 模块 | 状态 | 产出文件 | 最近测试命令 | 通过摘要（含退出码/提交或版本） |
| --- | --- | --- | --- | --- |
| 01 数据模型与存储 | done | src/store.py | pytest tests/test_01.py | 12/12 passed, exit 0 |
| 02 主循环与控制流 | done | src/loop.py | pytest tests/test_02.py | 18/18 passed, exit 0 |
""",
        ),
        (
            "invalid_tier_placeholder",
            False,
            """# Agent Kernel 施工进度

- 工程等级：Lite / Standard / Production

| 模块 | 状态 | 产出文件 | 最近测试命令 | 通过摘要 |
| --- | --- | --- | --- | --- |
| 01 数据模型与存储 | pending | - | - | - |
""",
        ),
        (
            "invalid_status_value",
            False,
            """# Agent Kernel 施工进度

- 工程等级：Standard

| 模块 | 状态 | 产出文件 | 最近测试命令 | 通过摘要 |
| --- | --- | --- | --- | --- |
| 01 数据模型与存储 | completed | src/store.py | pytest tests/test_01.py | 12/12 passed, exit 0 |
""",
        ),
        (
            "invalid_done_missing_evidence_tbd",
            False,
            """# Agent Kernel 施工进度

- 工程等级：Lite

| 模块 | 状态 | 产出文件 | 最近测试命令 | 通过摘要 |
| --- | --- | --- | --- | --- |
| 02 主循环核心 | done | src/loop.py | pytest tests/test_02.py | TBD |
""",
        ),
        (
            "invalid_done_missing_evidence_dash",
            False,
            """# Agent Kernel 施工进度

- 工程等级：Standard

| 模块 | 状态 | 产出文件 | 最近测试命令 | 通过摘要 |
| --- | --- | --- | --- | --- |
| 01 数据模型与存储 | done | src/store.py | - | - |
""",
        ),
        (
            "invalid_multiple_in_progress",
            False,
            """# Agent Kernel 施工进度

- 工程等级：Standard

| 模块 | 状态 | 产出文件 | 最近测试命令 | 通过摘要 |
| --- | --- | --- | --- | --- |
| 01 数据模型与存储 | in_progress | src/store.py | - | - |
| 02 主循环与控制流 | in_progress | src/loop.py | - | - |
""",
        ),
    ]


def run_sample_tests() -> int:
    samples = build_sample_docs()
    passed = 0
    failed = 0

    print("Running .agent-kernel-progress.md validator self-tests:")
    for name, expect_valid, doc in samples:
        errors = validate_progress_text(doc)
        is_valid = len(errors) == 0
        if is_valid == expect_valid:
            passed += 1
            tag = "VALID" if expect_valid else "REJECTED"
            print(f"  [PASS] {name} (expected {tag})")
        else:
            failed += 1
            print(
                f"  [FAIL] {name}: expected {'VALID' if expect_valid else 'INVALID'}, "
                f"got {'VALID' if is_valid else errors}"
            )

    print(f"\nSample self-test summary: {passed}/{len(samples)} passed, {failed} failed.")
    return 0 if failed == 0 else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Validate an .agent-kernel-progress.md progress ledger."
    )
    parser.add_argument(
        "path",
        nargs="?",
        help="Path to .agent-kernel-progress.md file to validate.",
    )
    parser.add_argument(
        "--sample",
        action="store_true",
        help="Run built-in self-tests with valid and invalid sample progress ledgers.",
    )
    args = parser.parse_args(argv)

    if args.sample:
        return run_sample_tests()

    if not args.path:
        parser.error("Provide a progress file path or pass --sample for self-test.")

    target = Path(args.path)
    if not target.is_file():
        print(f"ERROR: Progress file not found: {target}", file=sys.stderr)
        return 1

    content = target.read_text(encoding="utf-8")
    errors = validate_progress_text(content)
    if errors:
        print(f"FAIL: {target} violated {len(errors)} progress ledger rule(s):")
        for err in errors:
            print(f"  - {err}")
        return 1

    print(f"PASS: {target} satisfies all progress ledger Hard Gate checks.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
