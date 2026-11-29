"""Build a CloudBalance deployment bundle strictly from Public-Version/.

Usage:
    python scripts/build_deploy_zip.py cb-deploy-v4.zip
"""

from __future__ import annotations

import argparse
import os
import sys
import zipfile
from collections.abc import Sequence
from pathlib import Path

INCLUDED_DIRS: tuple[str, ...] = ("backend", "worker", "scripts", "deploy", "frontend/dist")
INCLUDED_EXACT_ROOT_FILES: frozenset[str] = frozenset({"pytest.ini", "conftest.py"})
EXCLUDED_DIR_NAMES: frozenset[str] = frozenset(
    {
        "__pycache__",
        ".pytest_cache",
        ".ruff_cache",
        ".mypy_cache",
        ".hypothesis",
        "node_modules",
        "data",
        "archive",
        ".git",
        ".venv",
        "venv",
    }
)
EXCLUDED_FILE_SUFFIXES: tuple[str, ...] = (".pyc", ".pyo")
EXCLUDED_FILE_NAMES: frozenset[str] = frozenset({".env", ".DS_Store", "Thumbs.db"})


def _default_repo_root() -> Path:
    base = Path(__file__).resolve().parent.parent
    if base.name == "Public-Version":
        return base.parent
    return base


def _is_excluded(rel_posix: str, filename: str) -> bool:
    parts = rel_posix.split("/")
    if any(part in EXCLUDED_DIR_NAMES for part in parts[:-1]):
        return True
    if filename in EXCLUDED_FILE_NAMES or filename.endswith(EXCLUDED_FILE_SUFFIXES):
        return True
    return bool(filename.startswith(".env.") and filename != ".env.example")


def collect_deploy_files(source_dir: Path) -> list[tuple[Path, str]]:
    """Collect `(abs_path, arcname)` pairs exclusively inside `source_dir`."""
    src = source_dir.resolve()
    if not src.is_dir():
        raise FileNotFoundError(f"Public-Version source directory not found: {src}")

    entries: dict[str, Path] = {}

    for root_item in sorted(src.iterdir()):
        if not root_item.is_file():
            continue
        name = root_item.name
        if (name in INCLUDED_EXACT_ROOT_FILES or (name.startswith("requirements") and name.endswith(".txt"))) and not _is_excluded(
            name, name
        ):
            entries[name] = root_item

    for rel_dir in INCLUDED_DIRS:
        base = src / rel_dir
        if not base.is_dir():
            continue
        for dirpath, dirnames, filenames in os.walk(base):
            dirnames[:] = sorted(d for d in dirnames if d not in EXCLUDED_DIR_NAMES)
            for fname in sorted(filenames):
                full = Path(dirpath) / fname
                rel = full.relative_to(src).as_posix()
                if _is_excluded(rel, fname):
                    continue
                entries[rel] = full

    return [(entries[rel], rel) for rel in sorted(entries)]


def build_deploy_zip(
    output_path: Path,
    source_dir: Path | None = None,
) -> tuple[Path, int, list[str], int]:
    """Create deployment archive from `source_dir` (`Public-Version/`)."""
    repo_root = _default_repo_root()
    src = (source_dir or (repo_root / "Public-Version")).resolve()
    out = output_path if output_path.is_absolute() else (Path.cwd() / output_path)
    out = out.resolve()

    if out.name in {"cb-deploy-v2.zip", "cb-deploy-v3.zip"}:
        raise ValueError(f"Refusing to overwrite protected archive {out.name}")

    pairs = collect_deploy_files(src)
    out.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(out, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
        for abs_path, arcname in pairs:
            zf.write(abs_path, arcname=arcname)

    tops = sorted({arcname.split("/")[0] for _, arcname in pairs})
    return out, out.stat().st_size, tops, len(pairs)


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    repo_root = _default_repo_root()
    parser = argparse.ArgumentParser(
        description="Build CloudBalance deployment archive strictly from Public-Version/."
    )
    parser.add_argument(
        "output",
        type=Path,
        help="Output zip path (e.g. cb-deploy-v4.zip).",
    )
    parser.add_argument(
        "--source",
        type=Path,
        default=repo_root / "Public-Version",
        help="Public-Version source directory (default: <repo>/Public-Version).",
    )
    return parser.parse_args(list(argv) if argv is not None else None)


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    out, size_bytes, tops, file_count = build_deploy_zip(args.output, source_dir=args.source)
    print(f"ZIP_CREATED: {out}")
    print(f"SIZE_BYTES: {size_bytes} ({size_bytes / 1024:.1f} KiB)")
    print(f"FILE_COUNT: {file_count}")
    print(f"TOP_LEVEL_ENTRIES: {tops}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
