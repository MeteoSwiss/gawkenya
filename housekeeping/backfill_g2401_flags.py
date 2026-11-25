
"""Backfill G2401 Level-1 quality flags from solenoid valve states.

Rules:
    solenoid_valves == 0 -> flag 0 (valid)
    solenoid_valves == 1 -> flag 4 (span)
    solenoid_valves >  1 -> flag 2 (uncertain)

Other/missing valve states remain unclassified.

Existing non-null flags, including manual edits, are preserved by
default. Use --overwrite-all to recalculate flags for recognized states.

Dry run by default. --write enables atomic Parquet replacement.
--backup saves the original as g2401.parquet.bak.
"""

from __future__ import annotations

import argparse
import os
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path

import polars as pl

from processing.g2401 import G2401


@dataclass(frozen=True)
class BackfillResult:
    status: str
    changed_flags: int
    applicable_rows: int
    target_columns: tuple[str, ...]
    preserved_conflicts: int = 0


def reflag_g2401(
    df: pl.DataFrame,
    *,
    overwrite_all: bool = False,
) -> tuple[pl.DataFrame, BackfillResult]:
    """Calculate G2401 flags without changing any files."""

    if "solenoid_valves" not in df.columns:
        return df, BackfillResult("skipped", 0, 0, ())

    if df.is_empty():
        return df, BackfillResult("unchanged", 0, 0, ())

    state = pl.col("solenoid_valves").cast(
        pl.Float64, strict=False
    )
    applicable = (
        (state == 0) | (state == 1) | (state > 1)
    )
    applicable_rows = int(
        df.select(applicable.fill_null(False).sum()).item() or 0
    )

    if not applicable_rows:
        return df, BackfillResult("unchanged", 0, 0, ())

    importer = G2401()

    # Reuse the live importer's mapping and variable selection.
    suggested = importer.auto_flag_g2401_data(
        df, overwrite=True
    )

    targets = tuple(
        c for c in suggested.columns
        if c.startswith("f_") and c not in df.columns
    )
    existing_targets = tuple(
        c for c in suggested.columns
        if c.startswith("f_")
        and c in df.columns
        and c.removeprefix("f_") in df.columns
        and not c.removeprefix("f_").startswith("f_")
    )
    flag_columns = tuple(
        dict.fromkeys((*targets, *existing_targets))
    )

    if not flag_columns:
        return df, BackfillResult(
            "unchanged", 0, applicable_rows, ()
        )

    revised = (
        suggested
        if overwrite_all
        else importer.auto_flag_g2401_data(
            df, overwrite=False
        )
    )

    changed = 0
    conflicts = 0

    for name in flag_columns:
        prior = (
            df.get_column(name)
            if name in df.columns
            else pl.Series(
                name, [None] * df.height, dtype=pl.Int8
            )
        )

        desired = suggested.get_column(name)
        actual = revised.get_column(name)

        changed += int(
            (~prior.eq_missing(actual)).sum()
        )

        if not overwrite_all:
            conflicts += int(
                (
                    prior.is_not_null()
                    & desired.is_not_null()
                    & ~prior.eq_missing(desired)
                ).sum()
            )

    if not changed:
        return df, BackfillResult(
            "unchanged",
            0,
            applicable_rows,
            flag_columns,
            conflicts,
        )

    return revised, BackfillResult(
        "would-update",
        changed,
        applicable_rows,
        flag_columns,
        conflicts,
    )


def process_file(
    path: Path,
    *,
    write: bool = False,
    backup: bool = False,
    overwrite_all: bool = False,
) -> BackfillResult:
    """Backfill one Parquet file, optionally writing atomically."""

    source = pl.read_parquet(path)

    revised, result = reflag_g2401(
        source, overwrite_all=overwrite_all
    )

    if not write or result.status != "would-update":
        return result

    backup_path = path.with_name(path.name + ".bak")

    if backup and backup_path.exists():
        raise FileExistsError(
            f"Backup already exists: {backup_path}"
        )

    tmp_path: Path | None = None

    try:
        with tempfile.NamedTemporaryFile(
            prefix=f".{path.stem}-",
            suffix=".parquet",
            dir=path.parent,
            delete=False,
        ) as handle:
            tmp_path = Path(handle.name)

        revised.write_parquet(tmp_path)

        # Verify before replacing original file.
        if not pl.read_parquet(tmp_path).equals(revised):
            raise RuntimeError(
                f"Parquet verification failed: {path}"
            )

        if backup:
            shutil.copy2(path, backup_path)

        os.replace(tmp_path, path)

    finally:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)

    return BackfillResult(
        "updated",
        result.changed_flags,
        result.applicable_rows,
        result.target_columns,
        result.preserved_conflicts,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )

    parser.add_argument(
        "--root",
        type=Path,
        required=True,
        help="Level-1 root or station directory",
    )
    parser.add_argument(
        "--write",
        action="store_true",
        help="Apply changes; dry run by default",
    )
    parser.add_argument(
        "--backup",
        action="store_true",
        help="Save originals as g2401.parquet.bak",
    )
    parser.add_argument(
        "--overwrite-all",
        action="store_true",
        help="Replace existing flags for recognized valve states",
    )

    args = parser.parse_args(argv)

    if not args.root.is_dir():
        parser.error(f"Not a directory: {args.root}")

    paths = sorted(args.root.rglob("g2401.parquet"))

    if not paths:
        print(f"No g2401.parquet files found under {args.root}")
        return 1

    counts = {
        "changes": 0,
        "rows": 0,
        "conflicts": 0,
        "errors": 0,
    }

    for path in paths:
        try:
            info = process_file(
                path,
                write=args.write,
                backup=args.backup,
                overwrite_all=args.overwrite_all,
            )
        except Exception as exc:
            counts["errors"] += 1
            print(f"ERROR        {path}: {exc}")
            continue

        counts["changes"] += info.changed_flags
        counts["rows"] += info.applicable_rows
        counts["conflicts"] += info.preserved_conflicts

        print(
            f"{info.status.upper():<12} {path}  "
            f"eligible={info.applicable_rows:,}  "
            f"changed flags={info.changed_flags:,}  "
            f"preserved conflicts={info.preserved_conflicts:,}  "
            f"channels={len(info.target_columns)}"
        )

    print(
        f"TOTAL        files={len(paths)} "
        f"eligible={counts['rows']:,} "
        f"changed flags={counts['changes']:,} "
        f"preserved conflicts={counts['conflicts']:,} "
        f"errors={counts['errors']}"
    )

    return 1 if counts["errors"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
