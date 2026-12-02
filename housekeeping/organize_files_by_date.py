#!/usr/bin/env python3
"""Organize files recursively under ROOT/YYYY/MM/DD, using filename dates.

Dry run by default. Use --write to move files and remove empty directories.
Files without a valid, unambiguous date are left untouched. Identical
duplicates are removed; different contents are never overwritten.
Hidden paths and symbolic links are left untouched.
"""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from datetime import date, datetime
from pathlib import Path
import os
import re
import shutil


# Compact dates or timestamps: YYYYMMDD[HH[MM[SS]]].
COMPACT = re.compile(r"(?<!\d)((?:19|20)\d{6}(?:\d{2}){0,3})(?!\d)")
# Native exports and ISO-style names: YYYY_MM_DD or YYYY-MM-DD.
SEPARATED = re.compile(r"(?<!\d)((?:19|20)\d{2})([-_])(\d{2})\2(\d{2})(?!\d)")
FORMATS = {8: "%Y%m%d", 10: "%Y%m%d%H", 12: "%Y%m%d%H%M", 14: "%Y%m%d%H%M%S"}


def filename_date(name: str) -> date | None:
    dates: set[date] = set()
    for match in COMPACT.finditer(name):
        value = match.group(1)
        try:
            dates.add(datetime.strptime(value, FORMATS[len(value)]).date())
        except ValueError:
            continue
    for match in SEPARATED.finditer(name):
        try:
            dates.add(date(int(match[1]), int(match[3]), int(match[4])))
        except ValueError:
            continue
    return next(iter(dates)) if len(dates) == 1 else None


def identical(first: Path, second: Path) -> bool:
    """Compare complete file contents, not just timestamps or sizes."""
    if first.stat().st_size != second.stat().st_size:
        return False
    with first.open("rb") as a, second.open("rb") as b:
        while True:
            left, right = a.read(1024 * 1024), b.read(1024 * 1024)
            if left != right:
                return False
            if not left:
                return True


def organize(root: Path, *, write: bool = False) -> int:
    root = root.resolve(strict=True)
    files: list[Path] = []
    dirs: list[Path] = []
    # Do not touch hidden paths (including .git) or follow symlinks.
    for folder, subdirs, names in os.walk(root, followlinks=False):
        here = Path(folder)
        subdirs[:] = sorted(n for n in subdirs if not n.startswith(".")
                            and not (here / n).is_symlink())
        dirs.extend(here / n for n in subdirs)
        files.extend(here / n for n in names if not n.startswith(".")
                     and not (here / n).is_symlink() and (here / n).is_file())
    files.sort()
    dirs.sort(key=lambda p: (-len(p.parts), str(p)))
    plans: dict[Path, list[Path]] = defaultdict(list)
    counts: Counter[str] = Counter()
    for source in files:
        day = filename_date(source.name)
        if day is None:
            counts["unrecognized"] += 1
            continue
        target = root / f"{day.year:04d}" / f"{day.month:02d}" / f"{day.day:02d}" / source.name
        if source == target:
            counts["already organized"] += 1
        else:
            plans[target].append(source)

    moved: set[Path] = set()
    added: set[Path] = set()
    move_key = "moved" if write else "would move"
    duplicate_key = "identical duplicates removed" if write else "would remove duplicates"

    def conflict(source: Path, target: Path, reason: str) -> None:
        print(f"CONFLICT  {source.relative_to(root)} -> {target.relative_to(root)} ({reason})")
        counts["conflicts"] += 1

    def discard_duplicate(source: Path, canonical: Path, target: Path) -> None:
        # Recheck contents before deleting, even after a group comparison.
        if write:
            if canonical.is_symlink() or source.is_symlink() or not identical(source, canonical):
                raise OSError("Duplicate changed during processing; retained")
            source.unlink()
        print(f"{'DUPLICATE REMOVED' if write else 'WOULD REMOVE DUPLICATE'}  "
              f"{source.relative_to(root)} (identical to {target.relative_to(root)})")
        moved.add(source)
        counts[duplicate_key] += 1

    for target, sources in sorted(plans.items()):
        parents = (target.parent, target.parent.parent, target.parent.parent.parent)
        if (target.is_symlink() or (target.exists() and not target.is_file())
                or any(p.is_symlink() or (p.exists() and not p.is_dir()) for p in parents)):
            for source in sources:
                conflict(source, target, "destination is blocked")
            continue
        try:
            if target.exists():
                # Existing canonical copy is retained, even if some other
                # sources with this filename have different contents.
                for source in sources:
                    if identical(source, target):
                        discard_duplicate(source, target, target)
                    else:
                        conflict(source, target, "different contents")
                continue

            # With no canonical copy, never choose arbitrarily between
            # different versions. Leave the entire conflicting group intact.
            first, *duplicates = sources
            if not all(identical(first, other) for other in duplicates):
                for source in sources:
                    conflict(source, target, "different contents; no canonical copy")
                continue
            if write:
                target.parent.mkdir(parents=True, exist_ok=True)
                if target.exists() or target.is_symlink():
                    raise FileExistsError(target)
                shutil.move(str(first), str(target))
            print(f"{'MOVED' if write else 'WOULD MOVE':<10} {first.relative_to(root)} -> {target.relative_to(root)}")
            moved.add(first)
            added.update((target, *parents))
            counts[move_key] += 1
            canonical = target if write else first
            for source in duplicates:
                discard_duplicate(source, canonical, target)
        except OSError as exc:
            print(f"ERROR     {target.relative_to(root)}: {exc}")
            counts["errors"] += 1

    # Walk deepest-first. In dry-run mode, simulate successful moves and
    # removal of empty child directories without touching the filesystem.
    removed: set[Path] = set()
    for folder in dirs:
        if folder in added:
            continue
        try:
            if write:
                empty = not any(folder.iterdir())
                if empty:
                    folder.rmdir()
            else:
                empty = all(p in moved or p in removed for p in folder.iterdir())
            if empty:
                removed.add(folder)
                print(f"{'REMOVED' if write else 'WOULD REMOVE':<12} {folder.relative_to(root)}/")
                counts["removed directories" if write else "would remove directories"] += 1
        except OSError as exc:
            print(f"ERROR     {folder.relative_to(root)}: {exc}")
            counts["errors"] += 1

    print("\n" + ("WRITE" if write else "DRY RUN") + " SUMMARY")
    print(f"Files inspected: {len(files):,}")
    for key in (move_key, duplicate_key, "already organized", "unrecognized",
                "conflicts", "removed directories" if write else "would remove directories", "errors"):
        print(f"{key.capitalize():<30} {counts[key]:,}")
    return int(bool(counts["errors"] or counts["conflicts"]))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True, help="Root directory to reorganize")
    parser.add_argument("--write", action="store_true", help="Apply changes (default: dry run)")
    args = parser.parse_args()
    if not args.root.is_dir():
        parser.error(f"Not a directory: {args.root}")
    return organize(args.root, write=args.write)


if __name__ == "__main__":
    raise SystemExit(main())
