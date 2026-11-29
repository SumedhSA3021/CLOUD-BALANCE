"""Verify SHA-256 byte-for-byte parity between Public-Version/ and root mirror trees.

Usage:
    python scripts/check_tree_parity.py
"""

from __future__ import annotations

import argparse
import hashlib
import os
import sys
from collections.abc import Sequence
from pathlib import Path

SYNC_TREES: tuple[str, ...] = ("backend", "worker", "scripts", "frontend/dist")
IGNORED_DIR_NAMES: frozenset[str] = frozenset(
    {
        "__pycache__",
        ".pytest_cache",
        ".ruff_cache",
        ".mypy_cache",
        ".hypothesis",
        "node_modules",
        ".git",
    }
)
IGNORED_FILE_SUFFIXES: tuple[str, ...] = (".pyc", ".pyo")
IGNORED_FILE_NAMES: frozenset[str] = frozenset({".DS_Store", "Thumbs.db"})


def _default_repo_root() -> Path:
    base = Path(__file__).resolve().parent.parent
    if base.name == "Public-Version":
        return base.parent
    return base


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _collect_tree_hashes(root: Path, subtrees: Sequence[str]) -> dict[str, str]:
    files: dict[str, str] = {}
    for tree in subtrees:
        base = root / tree
        if not base.is_dir():
            continue
        for dirpath, dirnames, filenames in os.walk(base):
            dirnames[:] = sorted(d for d in dirnames if d not in IGNORED_DIR_NAMES)
            for fname in sorted(filenames):
                if fname in IGNORED_FILE_NAMES or fname.endswith(IGNORED_FILE_SUFFIXES):
                    continue
                full = Path(dirpath) / fname
                rel = full.relative_to(root).as_posix()
                files[rel] = _sha256_file(full)
    return files


def compare_trees(
    source_dir: Path | None = None,
    target_dir: Path | None = None,
    trees: Sequence[str] = SYNC_TREES,
) -> list[str]:
    """Compare synced subtrees between `source_dir` (Public-Version) and `target_dir` (root)."""
    repo_root = _default_repo_root()
    src = (source_dir or (repo_root / "Public-Version")).resolve()
    dst = (target_dir or repo_root).resolve()

    src_hashes = _collect_tree_hashes(src, trees)
    dst_hashes = _collect_tree_hashes(dst, trees)

    mismatches: list[str] = []
    for rel in sorted(set(src_hashes) | set(dst_hashes)):
        src_sha = src_hashes.get(rel)
        dst_sha = dst_hashes.get(rel)
        if src_sha is None:
            mismatches.append(f"EXTRA_IN_TARGET: {rel}")
        elif dst_sha is None:
            mismatches.append(f"MISSING_IN_TARGET: {rel}")
        elif src_sha != dst_sha:
            mismatches.append(
                f"HASH_MISMATCH: {rel} (source={src_sha[:12]} != target={dst_sha[:12]})"
            )
    return mismatches


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    repo_root = _default_repo_root()
    parser = argparse.ArgumentParser(
        description="Check SHA-256 parity of synced code/dist trees between Public-Version/ and root."
    )
    parser.add_argument(
        "--source",
        type=Path,
        default=repo_root / "Public-Version",
        help="Source-of-truth directory (default: Public-Version/).",
    )
    parser.add_argument(
        "--target",
        type=Path,
        default=repo_root,
        help="Mirror target directory (default: repo root).",
    )
    return parser.parse_args(list(argv) if argv is not None else None)


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    mismatches = compare_trees(source_dir=args.source, target_dir=args.target)
    if mismatches:
        print(f"PARITY FAIL: {len(mismatches)} mismatch(es) found:")
        for item in mismatches:
            print(f"  - {item}")
        return 1
    src_count = len(_collect_tree_hashes(args.source.resolve(), SYNC_TREES))
    print(f"PARITY OK: {src_count} files match across {', '.join(SYNC_TREES)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
