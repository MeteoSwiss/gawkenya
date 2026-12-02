#!/usr/bin/env python3
"""Plot one station/instrument variable for a calendar year (UTC).

Drop into gawkenya/toolbox/plot_full_year_data.py. Requires polars and matplotlib.
Data are read from a sibling gawkenyadata repository by default.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timedelta
from pathlib import Path
import sys


DEFAULT_ROOT = Path(__file__).resolve().parents[1].parent / "gawkenyadata"


def parser_factory() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=DEFAULT_ROOT,
                        help="gawkenyadata root (default: sibling of gawkenya)")
    parser.add_argument("--station", required=True, help="Station, e.g. mkn, nrb, buc")
    parser.add_argument("--instrument", required=True, help="Parquet instrument name, e.g. 49i")
    parser.add_argument("--variable", required=True, help="Data column, e.g. o3, CO2_dry")
    parser.add_argument("--year", type=int, required=True, help="Calendar year (UTC)")
    parser.add_argument("--source", choices=("level1", "level2"), default="level1",
                        help="Read monthly Level 1 or annual Level 2 files")
    parser.add_argument("--resolution", choices=("raw", "hourly", "daily"), default=None,
                        help="Default: raw for Level 1, hourly for Level 2")
    parser.add_argument("--flags", choices=("unflagged", "all"), default="all",
                        help="Include all flags (default), or only flag 0 and null")
    parser.add_argument("--unit", default=None, help="Optional y-axis unit, e.g. ppb")
    parser.add_argument("--output", type=Path, help="Write figure to this path (e.g. .png, .pdf)")
    parser.add_argument("--show", action="store_true", help="Show plot even when --output is used")
    return parser


def source_files(args: argparse.Namespace) -> list[Path]:
    station = args.station.lower()
    year = str(args.year)
    if args.source == "level1":
        directory = args.root / "level1" / station / year
        files = sorted(directory.glob(f"[01][0-9]/{args.instrument}.parquet"))
    else:
        if args.resolution == "raw":
            raise ValueError("--resolution raw is only available with --source level1")
        file = (args.root / "level2" / station / year /
                f"{station}_{args.instrument}_{args.resolution}_{year}.parquet")
        files = [file] if file.is_file() else []
    if not files:
        raise FileNotFoundError(
            f"No {args.source} Parquet files for {station}/{args.instrument}/{year} "
            f"under {args.root}"
        )
    return files


def read_data(files: list[Path], variable: str, year: int, flags: str):
    """Read only dtm, variable and its flag; return sorted Polars frame."""
    import polars as pl

    frames = []
    missing_flag = 0
    for path in files:
        try:
            schema = pl.read_parquet_schema(path)
            if variable not in schema:
                print(f"Skipping {path}: no column {variable!r}", file=sys.stderr)
                continue
            if "dtm" not in schema:
                raise ValueError("Missing timestamp column 'dtm'")
            flag_name = f"f_{variable}"
            columns = ["dtm", variable]
            if flag_name in schema:
                columns.append(flag_name)
                flag_expr = pl.col(flag_name).cast(pl.Int16, strict=True)
            else:
                missing_flag += 1
                flag_expr = pl.lit(None, dtype=pl.Int16)

            # Materialize each file independently: monthly Parquet schemas
            # may differ in timestamp units, timezone and numeric types.
            frame = pl.read_parquet(path, columns=columns)
            dtype = frame.schema["dtm"]
            dtm = pl.col("dtm")
            if isinstance(dtype, pl.Datetime) and dtype.time_zone is not None:
                dtm = dtm.dt.convert_time_zone("UTC").dt.replace_time_zone(None)
            elif dtype == pl.String:
                dtm = dtm.str.to_datetime(time_zone="UTC").dt.replace_time_zone(None)
            elif not isinstance(dtype, pl.Datetime) and dtype != pl.Date:
                raise ValueError(f"Unsupported dtm type: {dtype}")
            frame = (frame.select(
                dtm.cast(pl.Datetime("us")).alias("dtm"),
                pl.col(variable).cast(pl.Float64, strict=False).alias("value"),
                flag_expr.alias("flag"),
            ).filter(pl.col("dtm").dt.year() == year)
             .filter(pl.col("value").is_finite()))
            frames.append(frame)
            print(f"  {path.name} ({path.parent.name}): {frame.height:,} observations")
        except (pl.exceptions.PolarsError, ValueError, OSError) as exc:
            raise ValueError(f"Cannot read {path}: {type(exc).__name__}: {exc}") from exc
    if not frames:
        raise ValueError(f"Variable {variable!r} not found in any input file")
    df = pl.concat(frames, how="vertical").sort("dtm")
    total = df.height
    if flags == "unflagged":
        df = df.filter((pl.col("flag") == 0) | pl.col("flag").is_null())
    if missing_flag:
        print(f"Note: {missing_flag} file(s) had no f_{variable} column; "
              "those observations were treated as unflagged (null).", file=sys.stderr)
    print(f"Read {total:,} finite observations; retained {df.height:,} "
          f"with --flags {flags}.")
    if df.is_empty():
        raise ValueError("No observations remain for the requested year and flag filter")
    return df


def aggregate(df, source: str, resolution: str):
    if source == "level1" and resolution != "raw":
        import polars as pl
        every = "1h" if resolution == "hourly" else "1d"
        df = (df.group_by_dynamic("dtm", every=every, group_by="flag")
              .agg(pl.col("value").mean().alias("value"))
              .sort("dtm"))
    return df


def plot_data(df, args: argparse.Namespace) -> None:
    import matplotlib.pyplot as plt
    import matplotlib.dates as mdates

    dates = df["dtm"].to_list()
    values = df["value"].to_list()
    fig, ax = plt.subplots(figsize=(15, 4.5))

    if args.source == "level1":
        import polars as pl

        # Draw valid data first so rare QC events remain visible.
        styles = [(0, "Valid", "blue"), (None, "Unflagged", "magenta"),
                  (2, "Uncertain / transient", "gray"), (1, "Invalid", "red"),
                  (3, "Zero", "cyan"), (4, "Span", "brown"),
                  (5, "Zero check", "orange"), (6, "Span check", "purple")]
        known = [flag for flag, _, _ in styles if flag is not None]
        for flag in sorted(set(df["flag"].drop_nulls().to_list()) - set(known)):
            styles.append((flag, "Unknown", "black"))
        for flag, label, color in styles:
            mask = pl.col("flag").is_null() if flag is None else pl.col("flag") == flag
            subset = df.filter(mask)
            if subset.is_empty():
                continue
            ax.plot(subset["dtm"].to_list(), subset["value"].to_list(),
                    linestyle="none", marker=".", markersize=1.5,
                    color=color, rasterized=True,
                    label=f"{flag if flag is not None else 'Null'}: {label}")
        ax.legend(loc="upper center", bbox_to_anchor=(0.5, -0.16),
                  ncol=8, fontsize=8, markerscale=4, frameon=False,
                  columnspacing=0.9, handletextpad=0.3)
    else:
        # Break the line where entire averaging periods are missing.
        step = timedelta(hours=1) if args.resolution == "hourly" else timedelta(days=1)
        x, y = [], []
        previous = None
        for date, value in zip(dates, values):
            if previous is not None and date - previous > 1.5 * step:
                x.append(previous + step)
                y.append(float("nan"))
            x.append(date)
            y.append(value)
            previous = date
        ax.plot(x, y, linewidth=0.8, rasterized=True)

    ax.set_xlim(
        float(mdates.date2num(datetime(args.year, 1, 1))),
        float(mdates.date2num(datetime(args.year + 1, 1, 1))),
    )
    ax.xaxis.set_major_locator(mdates.MonthLocator())
    ax.xaxis.set_major_formatter(mdates.DateFormatter("%b"))
    ax.set_ylabel(f"{args.variable} [{args.unit}]" if args.unit else args.variable)
    ax.set_xlabel(f"{args.year} (UTC)")
    ax.set_title(f"{args.station.upper()}  /  {args.instrument}  /  {args.variable}"
                 f"  ·  {args.source}, {args.resolution}, {args.flags}")
    ax.grid(True, alpha=0.25)
    fig.tight_layout()
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        fig.savefig(args.output, dpi=180)
        print(f"Saved {args.output}")
    if args.show or not args.output:
        plt.show()
    plt.close(fig)


def main(argv: list[str] | None = None) -> int:
    parser = parser_factory()
    args = parser.parse_args(argv)
    if args.resolution is None:
        args.resolution = "raw" if args.source == "level1" else "hourly"
    try:
        files = source_files(args)
        print(f"Reading {len(files)} Parquet file(s) from {args.source}...")
        df = read_data(files, args.variable, args.year, args.flags)
        df = aggregate(df, args.source, args.resolution)
        if args.source == "level1" and args.resolution != "raw":
            print("Averaged separately for each flag; different flags are never mixed.")
        print(f"Plotting {df.height:,} timestamps.")
        plot_data(df, args)
    except (FileNotFoundError, ValueError) as exc:
        parser.error(str(exc))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
