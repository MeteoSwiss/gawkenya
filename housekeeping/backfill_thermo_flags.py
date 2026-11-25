"""Backfill O3 quality flags in existing Thermo 49C/49i Level-1 Parquet files.

The backfill and the live processor use the SAME model-specific decoder:
    processing.thermo.classify_thermo_flags

Safe defaults:
- Dry-run unless --write; optional --backup and atomic file replacement.
- Discover only 49c.parquet / tei49c.parquet / 49i.parquet / tei49i.parquet.
- Create f_o3 where absent, or replace existing null/0 values.
- Preserve ALL existing nonzero QC flags by default, including on 49i records
  whose instrument status indicates ozonator ON. This status is now ignored.
- Optional --repair-previous-ozonator-invalid is an explicit migration aid for
  previous automatic invalidation: see warnings about manual QC provenance.
- Use --overwrite-all ONLY after inspecting dry-run results: it may destroy
  manually assigned QC flags. No flag provenance exists in historical files.
- Leave ozone measurements, raw 'flags', other columns and row order unchanged.

Examples (from the gawkenya repository root):

    python -m housekeeping.backfill_thermo_flags \\
      --root /product_data/data/pay/Kenya/git/gawkenyadata/level1/mkn

    python -m housekeeping.backfill_thermo_flags \\
      --root /product_data/data/pay/Kenya/git/gawkenyadata/level1 \\
      --instrument 49i --write --backup
"""

from __future__ import annotations

import argparse
import math
import os
import re
import shutil
import tempfile
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

import polars as pl

from processing.thermo import (
    classify_thermo_flags,
    normalize_thermo_flags,
    thermo_ozonator_is_on,
)


_MODEL_NAMES = {
    "49c": "49c", "tei49c": "49c",
    "49i": "49i", "tei49i": "49i",
}


@dataclass(frozen=True)
class BackfillResult:
    status: str  # skipped, unchanged, would-update, updated
    rows: int
    changed_flags: int
    protected_flags: int
    expected_valid: int
    expected_invalid: int
    expected_uncertain: int
    malformed_status: int
    model: str
    reason: str = ""


def model_from_path(path: Path) -> str | None:
    """Recognize exact Level-1 instrument Parquet names, excluding Level-2."""
    if path.suffix.lower() != ".parquet":
        return None
    return _MODEL_NAMES.get(path.stem.lower())


def discover_files(root: Path, *, instrument: str = "all", year: int | None = None) -> list[Path]:
    """Find only the supported Level-1 instrument filenames."""
    if instrument not in ("all", "49c", "49i"):
        raise ValueError(f"Unsupported instrument: {instrument}")
    files: list[Path] = []
    for path in root.rglob("*.parquet"):
        model = model_from_path(path)
        if model is None or (instrument != "all" and model != instrument):
            continue
        if year is not None and str(year) not in path.parent.parts:
            continue
        files.append(path)
    return sorted(files)


def _matching_column(df: pl.DataFrame, name: str) -> str | None:
    matches = [c for c in df.columns if c.casefold() == name.casefold()]
    if len(matches) > 1:
        raise ValueError(f"Ambiguous {name} column: {matches}")
    return matches[0] if matches else None


def _parse_existing_flag(value: object) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError(f"Invalid boolean QC flag: {value!r}")
    # Polars Series.to_list() yields ordinary Python scalar values. Narrowing
    # the type explicitly is both safer than coercing arbitrary objects and
    # understood by Pylance (int(object) is not type-safe).
    if isinstance(value, int):
        parsed = value
    elif isinstance(value, str):
        if not re.fullmatch(r"[+-]?\d+", value.strip()):
            raise ValueError(f"Existing f_o3 contains non-numeric value {value!r}")
        parsed = int(value.strip())
    elif isinstance(value, float):
        if not math.isfinite(value) or not value.is_integer():
            raise ValueError(f"Existing f_o3 contains non-integral value {value!r}")
        parsed = int(value)
    else:
        raise ValueError(f"Existing f_o3 cannot be read as integer: {value!r}")
    # This also guarantees conversion to Int8 when cleaning legacy string data.
    if not 0 <= parsed <= 127:
        raise ValueError(f"Existing f_o3 is outside supported nonnegative Int8 range: {parsed}")
    return parsed


def reflag_thermo(
    df: pl.DataFrame,
    model: str,
    *,
    overwrite_all: bool = False,
    repair_previous_ozonator_invalid: bool = False,
) -> tuple[pl.DataFrame, BackfillResult]:
    """Return a new frame and statistics without modifying storage.

    Default is deliberately conservative: replace 0/NULL and preserve ALL
    existing nonzero flags, including manual invalid=1. Ozonator status has no
    QC effect. With --overwrite-all, every row is assigned the decoder output.

    If an older ozonator-on policy was used to set invalid=1, the optional
    repair_previous_ozonator_invalid=True reclassifies only those rows where
    the reported ozonator is on, old flag is 1 and the new decoder returns 0/2.
    Because stored data have no flag provenance, this can also replace a
    manually assigned invalid=1: review the dry run and back up the files.
    """
    model = _MODEL_NAMES.get(model.lower(), "")
    if not model:
        raise ValueError("model must be 49c/tei49c or 49i/tei49i")

    flags_name = _matching_column(df, "flags")
    ozone_name = _matching_column(df, "o3")
    output_name = _matching_column(df, "f_o3")
    if flags_name is None or ozone_name is None:
        missing = [name for name, found in (("flags", flags_name), ("o3", ozone_name)) if found is None]
        return df, BackfillResult("skipped", df.height, 0, 0, 0, 0, 0, 0, model,
                                  "missing " + ", ".join(missing))
    if df.is_empty():
        return df, BackfillResult("unchanged", 0, 0, 0, 0, 0, 0, 0, model)

    raw_flags = df.get_column(flags_name).to_list()
    expected = [classify_thermo_flags(raw, model) for raw in raw_flags]
    old_values = ([_parse_existing_flag(value) for value in df.get_column(output_name).to_list()]
                  if output_name is not None else [None] * df.height)
    updated: list[int] = []
    changed = protected = 0
    for raw, old, desired in zip(raw_flags, old_values, expected, strict=True):
        repair_old_policy = (
            repair_previous_ozonator_invalid
            and old == 1
            and desired != 1
            and thermo_ozonator_is_on(raw, model)
        )
        replacement = (
            desired if (overwrite_all or repair_old_policy or old is None or old == 0)
            else old
        )
        updated.append(replacement)
        if old != replacement:
            changed += 1
        elif old is not None and old != desired and old != 0:
            protected += 1

    # A legacy f_o3 column can contain strings such as "0" and "3". Even when
    # the numerical QC decisions do not change, the output must be normalized
    # to an integer dtype. Otherwise an early return preserves the string
    # column, contradicting the backfill's documented behavior and its tests.
    integer_types = (
        pl.Int8, pl.Int16, pl.Int32, pl.Int64,
        pl.UInt8, pl.UInt16, pl.UInt32, pl.UInt64,
    )
    normalize_dtype = (
        output_name is None or df.schema[output_name] not in integer_types
    )
    status = "would-update" if changed or normalize_dtype else "unchanged"
    counts = Counter(expected)
    malformed = sum(normalize_thermo_flags(value) is None for value in raw_flags)
    info = BackfillResult(
        status, df.height, changed, protected,
        counts.get(0, 0), counts.get(1, 0), counts.get(2, 0), malformed, model,
    )
    if status == "unchanged":
        return df, info

    # Preserve existing integer dtypes, but convert legacy string/float QC
    # columns to Int8. The original row order and other columns are untouched.
    dtype = pl.Int8
    if output_name is not None and df.schema[output_name] in integer_types:
        dtype = df.schema[output_name]
    result = df.with_columns(pl.Series(output_name or "f_o3", updated, dtype=dtype))
    return result, info


def process_file(
    path: Path, *, write: bool = False, backup: bool = False,
    overwrite_all: bool = False,
    repair_previous_ozonator_invalid: bool = False,
) -> BackfillResult:
    """Dry-run or safely replace one monthly Parquet file."""
    path = Path(path)
    model = model_from_path(path)
    if model is None:
        raise ValueError(f"Not a recognized Thermo Level-1 Parquet filename: {path.name}")
    starting_stat = path.stat()
    original = pl.read_parquet(path)
    revised, info = reflag_thermo(
        original,
        model,
        overwrite_all=overwrite_all,
        repair_previous_ozonator_invalid=repair_previous_ozonator_invalid,
    )
    if info.status != "would-update" or not write:
        return info

    temporary: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb", prefix=f".{path.stem}-", suffix=".parquet",
            dir=path.parent, delete=False,
        ) as handle:
            temporary = Path(handle.name)
        revised.write_parquet(temporary)
        # Catch incomplete writes, dtype changes or row alterations before
        # touching the source file. Equivalent to the NE300 backfill safeguard.
        if not pl.read_parquet(temporary).equals(revised):
            raise RuntimeError(f"Parquet verification failed for {path}")
        now = path.stat()
        if (now.st_mtime_ns, now.st_size, now.st_ino) != (
            starting_stat.st_mtime_ns, starting_stat.st_size, starting_stat.st_ino
        ):
            raise RuntimeError(f"Source changed while processing (concurrent ingestion?): {path}")

        if backup:
            backup_path = path.with_name(path.name + ".bak")
            if backup_path.exists():
                raise FileExistsError(f"Backup already exists, refusing overwrite: {backup_path}")
            shutil.copy2(path, backup_path)
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    return BackfillResult(
        "updated", info.rows, info.changed_flags, info.protected_flags,
        info.expected_valid, info.expected_invalid, info.expected_uncertain,
        info.malformed_status, model,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--root", type=Path, required=True,
                        help="Station Level-1 root, e.g. gawkenyadata/level1/mkn; or all Level-1")
    parser.add_argument("--instrument", choices=("all", "49c", "49i"), default="all",
                        help="Process one model or both (default: all)")
    parser.add_argument("--year", type=int, default=None,
                        help="Optional year (YYYY), when using year/month Level-1 layout")
    parser.add_argument("--write", action="store_true", help="Apply changes; dry-run by default")
    parser.add_argument("--backup", action="store_true", help="Keep <filename>.parquet.bak originals")
    parser.add_argument("--overwrite-all", action="store_true",
                        help="DANGEROUS: replace even manual/special nonzero f_o3 flags")
    parser.add_argument(
        "--repair-previous-ozonator-invalid", action="store_true",
        help="Opt-in: reconsider prior invalid=1 when the ozonator bit is on "
             "but new decoder returns 0 or 2 (may override manual invalid=1)",
    )
    args = parser.parse_args(argv)
    if not args.root.is_dir():
        parser.error(f"Not a directory: {args.root}")
    if args.backup and not args.write:
        print("NOTE: --backup takes effect only together with --write")
    if args.overwrite_all:
        print("WARNING: --overwrite-all can erase manually assigned QC flags")
    if args.repair_previous_ozonator_invalid:
        print("WARNING: --repair-previous-ozonator-invalid may replace manually assigned invalid=1")
    print("NOTE: 49i ozonator status is ignored by QC; existing nonzero flags are preserved by default")
    files = discover_files(args.root, instrument=args.instrument, year=args.year)
    if not files:
        print(f"No matching 49C/49i Level-1 Parquet files found under {args.root}")
        return 1

    totals = Counter()
    errors = 0
    for path in files:
        try:
            info = process_file(
                path,
                write=args.write,
                backup=args.backup,
                overwrite_all=args.overwrite_all,
                repair_previous_ozonator_invalid=args.repair_previous_ozonator_invalid,
            )
        except Exception as exc:
            errors += 1
            print(f"ERROR         {path}: {exc}")
            continue
        totals["rows"] += info.rows
        totals["changed"] += info.changed_flags
        totals["protected"] += info.protected_flags
        totals["valid"] += info.expected_valid
        totals["invalid"] += info.expected_invalid
        totals["uncertain"] += info.expected_uncertain
        totals["malformed"] += info.malformed_status
        print(f"{info.status.upper():<12} {path}  rows={info.rows:,} "
              f"changed={info.changed_flags:,} protected={info.protected_flags:,} "
              f"expected(0/1/2)={info.expected_valid:,}/{info.expected_invalid:,}/{info.expected_uncertain:,} "
              f"bad-hex={info.malformed_status:,} {info.reason}")
    print(f"TOTAL         files={len(files):,} rows={totals['rows']:,} "
          f"changed={totals['changed']:,} protected={totals['protected']:,} "
          f"expected(0/1/2)={totals['valid']:,}/{totals['invalid']:,}/{totals['uncertain']:,} "
          f"bad-hex={totals['malformed']:,} errors={errors}")
    return 1 if errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
