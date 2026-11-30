"""Обход папок коллекции с учётом расширений и исключений."""

import os
import re
from collections.abc import Iterable
from dataclasses import dataclass, field


@dataclass(frozen=True)
class FoundFile:
    root: str
    rel_path: str
    size: int
    mtime_ns: int

    @property
    def abs_path(self) -> str:
        return join_path(self.root, self.rel_path)


@dataclass
class WalkResult:
    files: list[FoundFile] = field(default_factory=list)
    # Относительные пути, которые не удалось прочитать: их файлы нельзя считать пропавшими.
    unreadable: list[str] = field(default_factory=list)


def join_path(root: str, rel_path: str) -> str:
    return f"{root.rstrip('/')}/{rel_path}"


def path_key(root: str, rel_path: str) -> str:
    """Ключ пути без учёта регистра, как в Windows (в отличие от NOCASE, и для кириллицы)."""
    return join_path(root, rel_path).lower()


def compile_globs(globs: Iterable[str]) -> list[re.Pattern[str]]:
    return [re.compile(_glob_to_regex(g), re.IGNORECASE) for g in globs]


def walk(
    root: str,
    subdir: str,
    extensions: frozenset[str],
    excludes: list[re.Pattern[str]],
) -> WalkResult:
    """Рекурсивный обход root/subdir. Ссылки и junction на папки не обходятся."""
    result = WalkResult()
    stack = [subdir]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(join_path(root, current) if current else root) as entries:
                for entry in entries:
                    rel = f"{current}/{entry.name}" if current else entry.name
                    _visit(entry, root, rel, extensions, excludes, stack, result)
        except OSError:
            result.unreadable.append(current)
    result.files.sort(key=lambda f: f.rel_path.lower())
    return result


def _visit(
    entry: os.DirEntry[str],
    root: str,
    rel: str,
    extensions: frozenset[str],
    excludes: list[re.Pattern[str]],
    stack: list[str],
    result: WalkResult,
) -> None:
    try:
        if entry.is_dir(follow_symlinks=False):
            if not entry.is_junction() and not _excluded(rel + "/", excludes):
                stack.append(rel)
            return
        if not entry.is_file() or os.path.splitext(entry.name)[1].lower() not in extensions:
            return
        if _excluded(rel, excludes):
            return
        stat = entry.stat()
    except OSError:
        result.unreadable.append(rel)
        return
    result.files.append(FoundFile(root, rel, stat.st_size, stat.st_mtime_ns))


def _excluded(rel: str, excludes: list[re.Pattern[str]]) -> bool:
    return any(pattern.fullmatch(rel) for pattern in excludes)


def _glob_to_regex(glob: str) -> str:
    """`**/` — любое число папок (в том числе ноль), `*` и `?` не пересекают "/"."""
    tokens = {"**/": "(?:.*/)?", "**": ".*", "*": "[^/]*", "?": "[^/]"}
    parts = re.split(r"(\*\*/|\*\*|\*|\?)", glob)
    return "".join(tokens.get(part, re.escape(part)) for part in parts)
