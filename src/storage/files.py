"""Atomic JSON writes and confined paths for BenchForge artifacts."""

from pathlib import Path
from pathlib import PurePosixPath
from storage.json_io import write_json as write_json


# Resolve relative artifact paths within trusted roots, rejecting path traversal, links, and malformed references.
def safe_path(root: Path, relative: str, must_exist: bool = False) -> Path:
    root = root.resolve()
    rel = PurePosixPath(relative)
    if (
        not relative
        or "\\" in relative
        or ":" in relative
        or rel.is_absolute()
        or any(part in {".", ".."} for part in relative.split("/"))
    ):
        raise ValueError(f"Invalid relative artifact path: {relative}")
    path = root
    for part in rel.parts:
        path /= part
        if path.is_symlink():
            raise ValueError(f"Symlinks are forbidden: {relative}")
    # Resolve the existing ancestor rather than a not-yet-published path.
    # Windows can return an incomplete canonical path while a concurrent
    # publisher is creating the final directory or file.
    ancestor = path
    while ancestor != root:
        try:
            resolved = ancestor.resolve(strict=True)
        except FileNotFoundError:
            ancestor = ancestor.parent
            continue
        if not resolved.is_relative_to(root):
            raise ValueError(f"Artifact path escapes its root: {relative}")
        break
    if must_exist and not path.is_file():
        raise FileNotFoundError(relative)
    return path
