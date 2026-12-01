"""Expand brace alternatives and legacy comma lists for file tool globs."""

from __future__ import annotations

from collections import deque
from fnmatch import fnmatchcase
from itertools import pairwise
from pathlib import Path, PurePosixPath


_MAX_PATTERNS = 256


def _pattern_groups(
    pattern: str,
) -> tuple[list[int], tuple[int, int, list[int]] | None]:
    """Find list separators and the first brace group with alternatives."""
    separators: list[int] = []
    braces: list[tuple[int, list[int]]] = []
    group = None
    last_class_end = pattern.rfind("]")
    in_character_class = False
    for index, char in enumerate(pattern):
        if in_character_class:
            if char == "]":
                in_character_class = False
            continue
        if char == "[" and index < last_class_end:
            in_character_class = True
        elif char == "{":
            braces.append((index, []))
        elif char == "}" and braces:
            start, alternatives = braces.pop()
            if alternatives and (group is None or start < group[0]):
                group = start, index, alternatives
        elif char == ",":
            if braces:
                braces[-1][1].append(index)
            else:
                separators.append(index)
    return separators, group


def expand_glob_patterns(pattern: str) -> tuple[str, ...]:
    """Support brace alternatives and the existing top-level comma list."""
    separators, _ = _pattern_groups(pattern)
    if len(separators) + 1 > _MAX_PATTERNS:
        raise ValueError(f"glob 模式展开后最多 {_MAX_PATTERNS} 项")
    pending = deque(
        part
        for start, end in pairwise([-1, *separators, len(pattern)])
        if (part := pattern[start + 1:end].strip())
    )
    expanded: list[str] = []
    while pending:
        current = pending.popleft()
        _, group = _pattern_groups(current)
        if group is None:
            expanded.append(current)
            continue
        start, end, alternatives = group
        if len(pending) + len(expanded) + len(alternatives) + 1 > _MAX_PATTERNS:
            raise ValueError(f"glob 模式展开后最多 {_MAX_PATTERNS} 项")
        branches = [
            current[:start] + current[left + 1:right] + current[end + 1:]
            for left, right in pairwise([start, *alternatives, end])
        ]
        pending.extendleft(reversed(branches))
    return tuple(expanded)


def match_glob_patterns(relative_path: Path, name: str, patterns: tuple[str, ...]) -> bool:
    """Match a search-root-relative path including recursive ** segments."""
    parts = relative_path.parts
    for pattern in patterns:
        if "/" not in pattern:
            if fnmatchcase(name, pattern):
                return True
            continue
        positions = {0}
        for part in PurePosixPath(pattern).parts:
            if not positions:
                break
            if part == "**":
                positions = set(range(min(positions), len(parts) + 1))
            else:
                positions = {
                    position + 1 for position in positions
                    if position < len(parts) and fnmatchcase(parts[position], part)
                }
        if len(parts) in positions:
            return True
    return False
