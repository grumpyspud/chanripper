"""Content-based duplicate detection.

4chan publishes the MD5 of every attachment (base64-encoded). We use the same
encoding for hashes of files on disk so the two can be compared directly.
"""
from __future__ import annotations

import base64
import hashlib
from collections import defaultdict
from pathlib import Path
from typing import Callable

# Files the app writes next to media that are not media themselves.
SKIP_NAMES = {"thread.json", "thread.txt"}
SKIP_SUFFIXES = (".part",)


def md5_b64(path: str | Path) -> str:
    """Base64 MD5 of a file's bytes (the format 4chan uses)."""
    h = hashlib.md5()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return base64.b64encode(h.digest()).decode("ascii")


class HashCache:
    """md5 per (path, size, mtime) so repeat checks don't re-read big files."""

    def __init__(self) -> None:
        self._c: dict[tuple[str, int, int], str] = {}

    def md5(self, path: str | Path) -> str:
        p = Path(path)
        st = p.stat()
        key = (str(p), st.st_size, int(st.st_mtime_ns))
        got = self._c.get(key)
        if got is None:
            got = self._c[key] = md5_b64(p)
        return got


def _media_files(root: Path):
    for p in root.rglob("*"):
        try:
            if (p.is_symlink() or not p.is_file() or p.name in SKIP_NAMES
                    or p.name.endswith(SKIP_SUFFIXES)):
                continue
        except OSError:
            continue
        yield p


def _keep_key(p: Path):
    """Oldest copy wins; ties go to the shortest, then alphabetical, name."""
    try:
        mtime = p.stat().st_mtime
    except OSError:
        mtime = float("inf")
    return (mtime, len(p.name), str(p).lower())


def find_duplicates(root: str | Path, scope: str = "thread",
                    progress: Callable[[str], None] | None = None) -> list[dict]:
    """Groups of byte-identical files under `root`.

    scope "thread": a file only matches others in the same folder.
    scope "all":    a file matches any other file under root.
    Returns [{"size": int, "keep": Path, "dupes": [Path, ...]}], biggest
    reclaimable space first. Empty files are ignored.
    """
    root = Path(root)
    if not root.is_dir():
        return []
    by_size: dict[tuple, list[Path]] = defaultdict(list)
    for p in _media_files(root):
        try:
            size = p.stat().st_size
        except OSError:
            continue
        if size == 0:
            continue
        key = (str(p.parent) if scope != "all" else "", size)
        by_size[key].append(p)

    groups: list[dict] = []
    for (_, size), paths in by_size.items():
        if len(paths) < 2:
            continue
        by_hash: dict[str, list[Path]] = defaultdict(list)
        for p in paths:
            if progress:
                progress(str(p))
            try:
                by_hash[md5_b64(p)].append(p)
            except OSError:
                continue
        for same in by_hash.values():
            if len(same) < 2:
                continue
            same.sort(key=_keep_key)
            groups.append({"size": size, "keep": same[0], "dupes": same[1:]})
    groups.sort(key=lambda g: g["size"] * len(g["dupes"]), reverse=True)
    return groups


def delete_duplicates(root: str | Path, scope: str, paths: list[str | Path]
                      ) -> tuple[list[Path], list[tuple[Path, str]]]:
    """Delete the requested files, but only those a fresh scan still marks as
    removable duplicates. Anything else is refused, so a stale list can never
    delete the last copy of a file. Returns (deleted, failed)."""
    allowed = {p.resolve() for g in find_duplicates(root, scope)
               for p in g["dupes"]}
    deleted: list[Path] = []
    failed: list[tuple[Path, str]] = []
    for raw in paths:
        p = Path(raw)
        if p.resolve() not in allowed:
            failed.append((p, "not a removable duplicate (changed since scan?)"))
            continue
        try:
            p.unlink()
            deleted.append(p)
        except OSError as exc:
            failed.append((p, str(exc)))
    return deleted, failed
