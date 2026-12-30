#!/usr/bin/env python3
"""Check relative Markdown links and GitHub-style heading anchors across the repo.

Scans SKILL.md, README.md, references/*.md, assets/*.md, and evals/*.md while
ignoring fenced code blocks and inline code spans.

Usage:
    scripts/check_links.py
    scripts/check_links.py --root /path/to/repo
"""

from __future__ import annotations

import argparse
import re
import sys
import unicodedata
from pathlib import Path
from urllib.parse import unquote

REPO_ROOT = Path(__file__).resolve().parent.parent

IGNORED_SCHEMES = (
    "http://",
    "https://",
    "mailto:",
    "tel:",
    "data:",
    "javascript:",
)

FENCE_OPEN_RE = re.compile(r"^\s*(`{3,}|~{3,})")
ATX_HEADING_RE = re.compile(r"^\s{0,3}#{1,6}\s+(.+?)(?:\s+#+\s*)?$")


def strip_markdown_inline(text: str) -> str:
    """Strip inline Markdown formatting from a heading before slugification."""
    # Replace images ![alt](url) -> alt and links [label](url) -> label
    text = re.sub(r"!\[([^\]]*)\]\([^)]*\)", r"\1", text)
    text = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", text)
    # Remove HTML tags
    text = re.sub(r"<[^>]+>", "", text)
    # Unwrap inline code spans `code`
    text = re.sub(r"`([^`]*)`", r"\1", text)
    # Unwrap bold / italic / strikethrough markers
    text = re.sub(r"(\*\*|__)(.*?)\1", r"\2", text)
    text = re.sub(r"(\*|_)(.*?)\1", r"\2", text)
    text = re.sub(r"~~(.*?)~~", r"\1", text)
    return text.strip()


def github_slugify(heading_text: str) -> str:
    """Convert a Markdown heading to a GitHub-compatible anchor slug.

    Preserves CJK characters, Unicode letters/digits, underscores, hyphens,
    and converts ASCII spaces to hyphens while stripping punctuation.
    """
    cleaned = strip_markdown_inline(heading_text).lower()
    out: list[str] = []
    for ch in cleaned:
        if ch == " ":
            out.append("-")
        elif ch in ("-", "_"):
            out.append(ch)
        else:
            cat = unicodedata.category(ch)
            # Keep Letters (L*), Numbers (N*), Marks (M*)
            if cat and cat[0] in ("L", "N", "M"):
                out.append(ch)
            # Punctuation (P*) and Symbols (S*) are stripped
    return "".join(out)


def extract_heading_anchors(md_path: Path) -> set[str]:
    """Extract all GitHub-style heading anchors from a Markdown file."""
    anchors: set[str] = set()
    counts: dict[str, int] = {}
    in_fence = False
    fence_char = ""
    fence_len = 0

    text = md_path.read_text(encoding="utf-8")
    for line in text.splitlines():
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

        m_head = ATX_HEADING_RE.match(line)
        if not m_head:
            continue

        base = github_slugify(m_head.group(1))
        if not base:
            continue
        if base in counts:
            counts[base] += 1
            anchors.add(f"{base}-{counts[base]}")
        else:
            counts[base] = 0
            anchors.add(base)

    return anchors


def extract_links_from_line(line: str) -> list[tuple[str, str]]:
    """Extract non-image Markdown links [text](target) outside inline code spans."""
    links: list[tuple[str, str]] = []
    n = len(line)
    i = 0

    while i < n:
        ch = line[i]
        # Skip escaped characters
        if ch == "\\" and i + 1 < n:
            i += 2
            continue

        # Skip inline code spans outside links
        if ch == "`":
            tick_start = i
            while i < n and line[i] == "`":
                i += 1
            ticks = line[tick_start:i]
            close_idx = line.find(ticks, i)
            if close_idx != -1:
                i = close_idx + len(ticks)
            continue

        # Skip images ![alt](src)
        if ch == "!" and i + 1 < n and line[i + 1] == "[":
            i += 2
            continue

        if ch == "[":
            # Scan link text, allowing nested brackets and backtick spans
            j = i + 1
            depth = 1
            while j < n and depth > 0:
                if line[j] == "\\" and j + 1 < n:
                    j += 2
                    continue
                if line[j] == "`":
                    ts = j
                    while j < n and line[j] == "`":
                        j += 1
                    t = line[ts:j]
                    cidx = line.find(t, j)
                    if cidx != -1:
                        j = cidx + len(t)
                    continue
                if line[j] == "[":
                    depth += 1
                elif line[j] == "]":
                    depth -= 1
                    if depth == 0:
                        break
                j += 1

            if depth == 0 and j + 1 < n and line[j + 1] == "(":
                label = line[i + 1 : j]
                k = j + 2
                paren_depth = 1
                while k < n and paren_depth > 0:
                    if line[k] == "\\" and k + 1 < n:
                        k += 2
                        continue
                    if line[k] == "(":
                        paren_depth += 1
                    elif line[k] == ")":
                        paren_depth -= 1
                        if paren_depth == 0:
                            break
                    k += 1
                if paren_depth == 0:
                    raw_target = line[j + 2 : k].strip()
                    links.append((label, raw_target))
                    i = k + 1
                    continue
        i += 1

    return links


def normalize_link_target(raw_target: str) -> str:
    """Strip optional title and angle brackets from a Markdown link destination."""
    target = raw_target.strip()
    if target.startswith("<"):
        end = target.find(">")
        if end != -1:
            return target[1:end].strip()
    # Strip optional title after whitespace: url "title" or url 'title'
    parts = target.split(None, 1)
    return parts[0] if parts else ""


def collect_markdown_files(root: Path) -> list[Path]:
    files: list[Path] = []
    for top in ("SKILL.md", "README.md"):
        p = root / top
        if p.is_file():
            files.append(p)
    for subdir in ("references", "assets", "evals"):
        d = root / subdir
        if d.is_dir():
            files.extend(sorted(d.glob("*.md")))
    return files


def check_links(root: Path) -> tuple[int, list[str]]:
    md_files = collect_markdown_files(root)
    anchor_cache: dict[Path, set[str]] = {}
    total_checked = 0
    broken: list[str] = []

    for md_file in md_files:
        rel_src = md_file.relative_to(root)
        in_fence = False
        fence_char = ""
        fence_len = 0

        lines = md_file.read_text(encoding="utf-8").splitlines()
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

            for _label, raw_target in extract_links_from_line(line):
                target = normalize_link_target(raw_target)
                if not target:
                    continue
                lower_t = target.lower()
                if lower_t.startswith(IGNORED_SCHEMES):
                    continue

                total_checked += 1
                if "#" in target:
                    path_part, anchor_part = target.split("#", 1)
                else:
                    path_part, anchor_part = target, ""

                if path_part:
                    target_path = (md_file.parent / unquote(path_part)).resolve()
                else:
                    target_path = md_file.resolve()

                if not target_path.exists():
                    broken.append(
                        f"{rel_src}:{lineno}: broken file link -> {target}"
                    )
                    continue

                if anchor_part:
                    if not target_path.is_file():
                        broken.append(
                            f"{rel_src}:{lineno}: anchor target is not a file -> {target}"
                        )
                        continue
                    if target_path not in anchor_cache:
                        anchor_cache[target_path] = extract_heading_anchors(
                            target_path
                        )
                    normalized_anchor = unquote(anchor_part).strip().lower()
                    if normalized_anchor not in anchor_cache[target_path]:
                        broken.append(
                            f"{rel_src}:{lineno}: broken anchor #{anchor_part} in {target_path.name} -> {target}"
                        )

    return total_checked, broken


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Verify relative Markdown links and heading anchors."
    )
    parser.add_argument(
        "--root",
        type=Path,
        default=REPO_ROOT,
        help="Repository root directory (default: script parent repo).",
    )
    args = parser.parse_args(argv)

    root = args.root.resolve()
    total_checked, broken = check_links(root)
    print(f"Checked {total_checked} relative Markdown links under {root}.")
    if broken:
        print(f"Found {len(broken)} broken link(s):")
        for item in broken:
            print(f"  - {item}")
        return 1

    print("All relative links and heading anchors are valid.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
