#!/usr/bin/env python3
"""Import IQAir Dashboard raw-device ZIP/CSV exports into GAW Kenya Level 1.

Design:
* Read the CSV `Datetime_start(UTC)` as UTC, irrespective of the device timezone.
* Use the existing AVO level1 instant naming and canonical field names.
* Process one station/month at a time (ZIPs are streamed into temporary month CSVs).
* Preserve every pre-existing value and every pre-existing f_* flag. Only fill
  null cells and append previously absent timestamps. No replacement mode.
* Choose the most complete record for any duplicate exported UTC minute,
  breaking ties by the last occurrence in the supplied (sorted) archive order.
* Dry-run by default; --write enables atomic Parquet replacement after merging.
* Accept current flat and older instrument-subdirectory Level1 layouts.

Requires: Python 3.10+, PyYAML, and polars for Parquet processing.

``
python toolbox/import_iqair_avo_raw.py --root /product_data/data/pay/Kenya/git/gawkenyadata --report iqair-avo-dry-run.json --write
``
"""
from __future__ import annotations

import argparse
import csv
import io
import glob
import json
import logging
import os
import re
import shutil
import tempfile
import zipfile
from collections import Counter
from contextlib import ExitStack
from datetime import date, datetime, timezone
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

LOGGER = logging.getLogger("import_iqair_avo_raw")

DEFAULT_CONFIG = Path(__file__).resolve().parents[1] / "config" / "avo.yml"


@dataclass(frozen=True)
class Deployment:
    station: str
    instrument: str  # full Parquet basename, internally
    start: datetime | None
    end: datetime | None


# Normalized JSON/API names already used by the gawkenya AVO processor.
# Pressure is Pa in the CSV but hPa in the AirVisual API field `pr`.
FIELDS = {
    "AQI US": "pm25_aqius",
    "AQI CN": "pm25_aqicn",
    "PM2.5 (ug/m3)": "pm25_conc",
    "PM10 (ug/m3)": "pm10_conc",
    "PM1 (ug/m3)": "pm1",
    "CO2 (ppm)": "co2",
    "CO (ug/m3)": "co_conc",
    "TVOC (index)": "tvoc_index",
    "NOx (index)": "nox_index",
    "O3 (ug/m3)": "o3_conc",
    "NO2 (ug/m3)": "no2_conc",
    "Temperature (Celsius)": "tp",
    "Humidity (%)": "hm",
    "Outdoor PM2.5 (ug/m3)": "outdoor_pm25_conc",
    "HCHO (ppb)": "hcho_ppb",
    "TVOC (ppb)": "tvoc_ppb",
    "Pressure (pascal)": "pr",
    "Particle Count": "pnc",
    "Fan Speed Level": "fan_speed_level",
}
SLOT_FIELDS = {"co2": "co2", "pm1": "pm1", "pm10": "pm10_conc", "pm25": "pm25_conc",
               "pc": "pnc", "voc": "tvoc", "hcho": "hcho", "o3": "o3", "co": "co", "no2": "no2"}
for _slot in range(1, 5):
    for _raw_suffix, _normalized in SLOT_FIELDS.items():
        FIELDS[f"slot.{_slot}.{_raw_suffix}"] = f"slot{_slot}_{_normalized}"

BASE_COLUMNS = ["dtm", "ts", "source"]
NUMERIC_COLUMNS = list(FIELDS.values())
ALL_COLUMNS = BASE_COLUMNS + NUMERIC_COLUMNS
# Numeric variables that participate in regular Level1 flagging. For newly
# inserted records, 0 means the standard initial/unflagged Level1 state.
FLAG_FIELDS = {"co2", "pm1", "pm25_conc", "pm10_conc", "pr", "hm", "tp", "pnc",
               "co_conc", "o3_conc", "no2_conc", "tvoc_index", "nox_index",
               "outdoor_pm25_conc", "hcho_ppb", "tvoc_ppb"}


def utc_bound(value, label: str) -> datetime | None:
    """Date-only bounds mean midnight UTC; datetime bounds must be UTC-aware."""
    if value is None:
        return None
    if isinstance(value, date) and not isinstance(value, datetime):
        return datetime.combine(value, datetime.min.time())
    if isinstance(value, str):
        try:
            if re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
                return datetime.fromisoformat(value)
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError as exc:
            raise ValueError(f"Invalid UTC bound {label}: {value!r}") from exc
    if not isinstance(value, datetime) or value.tzinfo is None:
        raise ValueError(f"{label} must be a date or timezone-aware ISO datetime")
    return value.astimezone(timezone.utc).replace(tzinfo=None)


def load_mapping(path: Path) -> dict[str, list[Deployment]]:
    import yaml

    class UniqueLoader(yaml.SafeLoader):
        pass

    def unique_mapping(loader, node):
        result = {}
        for k, v in node.value:
            key = loader.construct_object(k)
            if key in result:
                raise ValueError(f"Duplicate YAML key {key!r} in {path}")
            result[key] = loader.construct_object(v)
        return result

    UniqueLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, unique_mapping)
    with path.open(encoding="utf-8") as stream:
        config = yaml.load(stream, Loader=UniqueLoader)
    if not isinstance(config, dict) or not isinstance(config.get("devices"), dict):
        raise ValueError(f"Expected top-level devices mapping in {path}")
    mapping = {}
    for source, entry in config["devices"].items():
        if not isinstance(source, str) or not source.strip() or source != source.strip():
            raise ValueError(f"Invalid Source identifier: {source!r}")
        if not isinstance(entry, dict) or not isinstance(entry.get("deployments"), list) or not entry["deployments"]:
            raise ValueError(f"Source {source!r} requires a nonempty deployments list")
        deployments = []
        for item in entry["deployments"]:
            if not isinstance(item, dict):
                raise ValueError(f"Invalid deployment for {source}")
            station, instrument = item.get("station"), item.get("instrument")
            if not isinstance(station, str) or not re.fullmatch(r"[a-z0-9][a-z0-9_-]*", station):
                raise ValueError(f"Invalid station for {source}: {station!r}")
            if (not isinstance(instrument, str) or not re.fullmatch(r"avo(?:-[a-zA-Z0-9_-]+)?", instrument)
                    or instrument.endswith("-instant")):
                raise ValueError(f"Invalid instrument for {source}: {instrument!r}; use avo-<name> without -instant.parquet")
            start = utc_bound(item.get("valid_from"), f"{source}.valid_from")
            end = utc_bound(item.get("valid_to"), f"{source}.valid_to")
            if start is not None and end is not None and start >= end:
                raise ValueError(f"Empty/reversed deployment interval for {source}")
            deployments.append(Deployment(station, instrument + "-instant.parquet", start, end))
        deployments.sort(key=lambda d: d.start or datetime.min)
        for previous, current in zip(deployments, deployments[1:]):
            if previous.end is None or current.start is None or previous.end > current.start:
                raise ValueError(f"Overlapping deployment intervals for {source}")
        mapping[source] = deployments
    # Reject two devices assigned to the same logical instrument simultaneously.
    by_target = {}
    for source, deployments in mapping.items():
        for d in deployments:
            by_target.setdefault((d.station, d.instrument), []).append((source, d))
    for target, items in by_target.items():
        items.sort(key=lambda item: item[1].start or datetime.min)
        for (src1, prev), (src2, cur) in zip(items, items[1:]):
            if prev.end is None or cur.start is None or prev.end > cur.start:
                raise ValueError(f"Overlapping assignments to {target}: {src1}, {src2}")
    return mapping


def destination_for(source: str, dt: datetime, mapping: dict[str, list[Deployment]]) -> tuple[str, str]:
    for d in mapping.get(source, []):
        if (d.start is None or d.start <= dt) and (d.end is None or dt < d.end):
            return d.station, d.instrument
    raise ValueError(f"No deployment for Source {source!r} at {dt.isoformat()}Z")


def station_directory(level1: Path, station: str) -> Path:
    # A path explicitly ending in the station is already station-specific.
    # Reject paths for a different station rather than nesting stations.
    if level1.name.lower() == station:
        return level1
    if level1.parent.name.lower() == "level1":
        raise ValueError(
            f"--level1 {level1} is a station directory for {level1.name!r}, "
            f"not {station!r}; use the common level1 root for multiple stations."
        )
    return level1 / station


def inputs_from_patterns(patterns: Iterable[str]) -> list[Path]:
    files: set[Path] = set()
    for pattern in patterns:
        p = Path(pattern)
        if p.is_dir():
            files.update(x for x in p.iterdir() if x.suffix.lower() in (".csv", ".zip"))
        else:
            files.update(Path(x) for x in glob.glob(pattern))
    chosen = sorted(x for x in files if x.suffix.lower() in (".csv", ".zip"))
    if not chosen:
        raise ValueError("No matching ZIP or CSV exports")
    return chosen


def read_raw_csvs(path: Path, stack: ExitStack):
    if path.suffix.lower() == ".zip":
        zf = stack.enter_context(zipfile.ZipFile(path))
        members = sorted(n for n in zf.namelist() if n.lower().endswith(".csv") and not n.startswith("__MACOSX/"))
        if not members:
            raise ValueError(f"No CSV in {path}")
        for name in members:
            text = stack.enter_context(io.TextIOWrapper(zf.open(name), encoding="utf-8-sig", newline=""))
            yield name, csv.DictReader(text)
    else:
        with path.open("r", encoding="utf-8-sig", newline="") as f:
            yield path.name, csv.DictReader(f)


def parse_utc(raw: str) -> datetime:
    # IQAir dashboard exports are explicitly marked UTC and use US month/day.
    return datetime.strptime(raw.strip(), "%m/%d/%Y %H:%M")


def to_string(value: str | None, field: str) -> str:
    if value is None or not value.strip():
        return ""
    if field == "pr":
        return format(float(value) / 100, ".12g")
    return value.strip()


def raw_records(paths):
    """Yield validated source, UTC timestamp and original CSV row."""
    for path in paths:
        LOGGER.info("Reading %s", path.name)
        with ExitStack() as stack:
            for member, reader in read_raw_csvs(path, stack):
                required = {"Source", "Datetime_start(UTC)"}
                if not required.issubset(reader.fieldnames or []):
                    raise ValueError(f"Missing required headers {required}: {path}::{member}")
                for number, row in enumerate(reader, start=2):
                    location = f"{path}::{member}:{number}"
                    source = (row.get("Source") or "").strip()
                    if not source or not row.get("Datetime_start(UTC)"):
                        raise ValueError(f"Missing Source or UTC timestamp at {location}")
                    try:
                        dt = parse_utc(row["Datetime_start(UTC)"])
                    except ValueError as exc:
                        raise ValueError(f"Invalid UTC timestamp at {location}") from exc
                    yield path, member, source, dt, row


def inventory(paths):
    stats = {}
    for path, member, source, dt, _ in raw_records(paths):
        key = (source, str(path), member)
        info = stats.setdefault(key, {"source": source, "file": str(path), "member": member,
                                      "first": dt, "last": dt, "rows": 0})
        info["first"] = min(info["first"], dt)
        info["last"] = max(info["last"], dt)
        info["rows"] += 1
    return [dict(v, first=v["first"].isoformat()+"Z", last=v["last"].isoformat()+"Z")
            for _, v in sorted(stats.items())]


def spool_path(tmp: Path, key: tuple[str, str, str]) -> Path:
    station, instrument, month = key
    return tmp / station / instrument / (month.replace("/", "") + ".csv")


def spool_exports(paths: list[Path], tmp: Path, mapping: dict[str, list[Deployment]]):
    """Route every record independently; abort entire import on unmapped records."""
    from collections import OrderedDict
    handles = OrderedDict()
    counts: Counter = Counter()
    sources: dict[str, set[str]] = {}
    unmapped = {}
    try:
        for path, member, source, dt, row in raw_records(paths):
            try:
                station, instrument = destination_for(source, dt, mapping)
            except ValueError:
                info = unmapped.setdefault(source, [0, dt, dt])
                info[0] += 1
                info[1] = min(info[1], dt)
                info[2] = max(info[2], dt)
                continue
            key = (station, instrument, dt.strftime("%Y/%m"))
            if key not in handles:
                # Limit open file descriptors for multi-year/multi-device exports.
                if len(handles) >= 32:
                    _, (old_handle, _) = handles.popitem(last=False)
                    old_handle.close()
                dest = spool_path(tmp, key)
                dest.parent.mkdir(parents=True, exist_ok=True)
                out = dest.open("a", encoding="utf-8", newline="")
                writer = csv.writer(out)
                handles[key] = (out, writer)
                if not counts[key]:
                    writer.writerow(ALL_COLUMNS)
            handles.move_to_end(key)
            writer = handles[key][1]
            values = [dt.strftime("%Y-%m-%d %H:%M:%S"),
                      dt.strftime("%Y-%m-%dT%H:%M:%SZ"), source]
            values.extend(to_string(row.get(raw), col) for raw, col in FIELDS.items())
            writer.writerow(values)
            counts[key] += 1
            sources.setdefault(station, set()).add(source)
    finally:
        for handle, _ in handles.values():
            handle.close()
    if unmapped:
        details = "; ".join(f"{src}: {n} rows ({first.isoformat()}Z to {last.isoformat()}Z)"
                            for src, (n, first, last) in sorted(unmapped.items()))
        raise ValueError(f"Unmapped Source/deployment: {details}. No Parquet files changed; update avo.yml.")
    if not counts:
        raise ValueError("No observation rows found")
    return counts, sources


def load_incoming(path: Path):
    import polars as pl
    df = pl.read_csv(path, infer_schema_length=0, null_values=[""], try_parse_dates=False)
    df = df.with_columns(
        pl.col("dtm").str.strptime(pl.Datetime("us"), "%Y-%m-%d %H:%M:%S", strict=True),
        *[pl.col(col).cast(pl.Float64, strict=False).alias(col) for col in NUMERIC_COLUMNS],
    )
    # A numeric NaN is not a valid measurement and should not block null-filling.
    df = df.with_columns(*[
        pl.when(pl.col(c).is_finite()).then(pl.col(c)).otherwise(None).alias(c)
        for c in NUMERIC_COLUMNS
    ])
    # Discard empty columns, especially unsupported or absent sensor slots.
    populated = [col for col in NUMERIC_COLUMNS if df.get_column(col).null_count() < df.height]
    df = df.select(BASE_COLUMNS + populated)
    completeness = (pl.sum_horizontal(*[pl.col(col).is_not_null().cast(pl.Int32)
                                        for col in populated]) if populated else pl.lit(0))
    df = df.with_row_index("__input_order").with_columns(
        completeness.alias("__complete")
    )
    duplicate_count = df.height - df.select("dtm").n_unique()
    # In a conflicting duplicate choose one WHOLE row, not a mixture of two
    # different readings. Prefer the more complete and then the later record.
    df = (df.sort(["dtm", "__complete", "__input_order"])
            .unique(subset=["dtm"], keep="last", maintain_order=True)
            .sort("dtm").drop("__complete", "__input_order"))
    return df, duplicate_count


def normalize_existing_dtm(df, path: Path):
    import polars as pl
    if "dtm" not in df.columns:
        raise ValueError(f"Existing Parquet missing dtm: {path}")
    dtype = df.schema["dtm"]
    if isinstance(dtype, pl.Datetime):
        if dtype.time_zone is not None:
            df = df.with_columns(pl.col("dtm").dt.convert_time_zone("UTC").dt.replace_time_zone(None))
        df = df.with_columns(pl.col("dtm").cast(pl.Datetime("us")))
    elif dtype == pl.Utf8:
        # ISO strings only: refuse ambiguous locale-specific timestamps.
        df = df.with_columns(pl.col("dtm").str.to_datetime(strict=True, time_zone=None)
                             .cast(pl.Datetime("us")))
    else:
        raise TypeError(f"Unexpected existing dtm dtype {dtype}: {path}")
    if df.select("dtm").n_unique() != df.height:
        raise ValueError(f"Existing Parquet has duplicate dtm values; refusing modification: {path}")
    return df



def align_existing_ts(old, incoming, path: Path):
    """Match existing `ts` representations without changing saved ts values."""
    import polars as pl
    if "ts" not in old.columns:
        return old, incoming
    dtype = old.schema["ts"]
    if dtype == pl.Utf8:
        return old, incoming
    if isinstance(dtype, pl.Datetime):
        expr = pl.col("dtm")
        if dtype.time_zone is not None:
            expr = expr.dt.replace_time_zone("UTC").dt.convert_time_zone(dtype.time_zone)
        return old, incoming.with_columns(expr.cast(dtype).alias("ts"))
    if dtype == pl.Date:
        return old, incoming.with_columns(pl.col("dtm").dt.date().alias("ts"))
    integral = {pl.Int8, pl.Int16, pl.Int32, pl.Int64, pl.UInt8, pl.UInt16, pl.UInt32, pl.UInt64}
    if dtype in integral:
        populated = old.get_column("ts").drop_nulls()
        if populated.is_empty():
            raise ValueError(f"Cannot infer existing numeric ts unit from empty column: {path}")
        sample = abs(int(populated[0]))
        unit = "s" if sample < 100_000_000_000 else "ms" if sample < 100_000_000_000_000 else "us"
        return old, incoming.with_columns(pl.col("dtm").dt.epoch(unit).cast(dtype, strict=True).alias("ts"))
    if dtype == pl.Null:
        return old.with_columns(pl.col("ts").cast(pl.Utf8)), incoming
    raise TypeError(f"Unsupported timestamp representation ts={dtype} in {path}")

def compatible_columns(old, incoming):
    """Safely harmonize overlap without truncating decimal measurements."""
    import polars as pl
    numeric_types = {pl.Float32, pl.Float64, pl.Int8, pl.Int16, pl.Int32, pl.Int64,
                     pl.UInt8, pl.UInt16, pl.UInt32, pl.UInt64}
    for col in set(old.columns).intersection(incoming.columns) - {"dtm"}:
        a, b = old.schema[col], incoming.schema[col]
        if a == b:
            continue
        if a == pl.Null:
            old = old.with_columns(pl.col(col).cast(b))
        elif b == pl.Null:
            incoming = incoming.with_columns(pl.col(col).cast(a))
        elif a == pl.Categorical and b == pl.Utf8:
            old = old.with_columns(pl.col(col).cast(pl.Utf8))
        elif a in numeric_types and b in numeric_types:
            # Preserve existing floating-point schema when possible; promote
            # existing integer measurements rather than lose decimals.
            if a in (pl.Float64, pl.Float32):
                incoming = incoming.with_columns(pl.col(col).cast(a, strict=True))
            elif b in (pl.Float64, pl.Float32):
                old = old.with_columns(pl.col(col).cast(pl.Float64))
                incoming = incoming.with_columns(pl.col(col).cast(pl.Float64))
            else:
                incoming = incoming.with_columns(pl.col(col).cast(a, strict=True))
        elif a == pl.Utf8:
            incoming = incoming.with_columns(pl.col(col).cast(pl.Utf8))
        else:
            raise TypeError(f"Incompatible existing/imported column {col}: {a}, {b}")
    return old, incoming


def add_new_flags(df, preexisting_flags: dict | None = None):
    """Populate initial flags only on NEW timestamps. Never touch old flags."""
    import polars as pl
    # Existing flag columns may cover variables absent from this CSV; preserve
    # those columns as null on appended timestamps.
    if preexisting_flags is not None:
        targets = preexisting_flags
    else:
        targets = {f"f_{col}": pl.Int8 for col in FLAG_FIELDS if col in df.columns}
    exprs = []
    for flag, dtype in targets.items():
        measure = flag.removeprefix("f_")
        if measure in df.columns:
            expr = pl.when(pl.col(measure).is_not_null()).then(pl.lit(0)).otherwise(None)
        else:
            expr = pl.lit(None)
        exprs.append(expr.cast(dtype).alias(flag))
    return df.with_columns(exprs) if exprs else df


def merge_month(old, incoming, path: Path):
    """Return merged dataframe and counts, keeping old non-null cells verbatim."""
    import polars as pl
    if old is None:
        return add_new_flags(incoming), dict(new=incoming.height, filled=0, ignored=0)

    old = normalize_existing_dtm(old, path)
    old, incoming = align_existing_ts(old, incoming, path)
    old, incoming = compatible_columns(old, incoming)
    old_cols = list(old.columns)
    incoming_cols = list(incoming.columns)
    overlap_data = [c for c in incoming_cols if c in old_cols and c != "dtm"]
    fresh_cols = [c for c in incoming_cols if c not in old_cols]
    incoming_existing = incoming.join(old.select("dtm"), on="dtm", how="semi")
    new = incoming.join(old.select("dtm"), on="dtm", how="anti")
    for flag, dtype in [(c, old.schema[c]) for c in old_cols if c.startswith("f_")]:
        if flag not in new.columns:
            if flag[2:] in new.columns:
                new = new.with_columns(
                    pl.when(pl.col(flag[2:]).is_not_null()).then(0).otherwise(None)
                    .cast(dtype).alias(flag)
                )
            else:
                new = new.with_columns(pl.lit(None).cast(dtype).alias(flag))

    # Only join the imported data fields, never the flags.
    data = incoming_existing.select(incoming_cols)
    joined = old.join(data, on="dtm", how="left", suffix="__iqair")
    additions = []
    filled = 0
    ignored = 0
    for c in overlap_data:
        imported = f"{c}__iqair"
        filled += joined.filter(pl.col(c).is_null() & pl.col(imported).is_not_null()).height
        ignored += joined.filter(pl.col(c).is_not_null() & pl.col(imported).is_not_null()
                                 & (pl.col(c) != pl.col(imported))).height
        additions.append(pl.coalesce(pl.col(c), pl.col(imported)).alias(c))
    old_extended = joined.with_columns(additions).drop([f"{c}__iqair" for c in overlap_data])
    # `data` introduced new columns directly, with null for old timestamps
    # not represented in the IQAir export. Preserve old metadata and flags.
    old_extended = old_extended.select(old_cols + fresh_cols)
    final_cols = old_cols + fresh_cols
    for col in final_cols:
        if col not in new.columns:
            new = new.with_columns(pl.lit(None).cast(old_extended.schema[col]).alias(col))
        elif new.schema[col] != old_extended.schema[col]:
            new = new.with_columns(pl.col(col).cast(old_extended.schema[col], strict=True))
    result = pl.concat([old_extended, new.select(final_cols)], how="vertical").sort("dtm")
    if result.height != old.height + new.height:
        raise AssertionError("Merged row count does not equal old + novel timestamps")
    return result, dict(new=new.height, filled=filled, ignored=ignored)


def atomic_write(df, path: Path, backup_existing: bool):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_name = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp", delete=False) as tmp:
            temp_name = tmp.name
        df.write_parquet(temp_name, compression="zstd")
        # Verify content before replacing original.
        import polars as pl
        verified = pl.read_parquet(temp_name)
        if verified.height != df.height or verified.columns != df.columns:
            raise IOError(f"Parquet verification failed: {path}")
        if backup_existing and path.exists():
            backup_path = path.with_name(path.name + ".before-iqair.bak")
            if not backup_path.exists():
                shutil.copy2(path, backup_path)
                LOGGER.info("Saved original: %s", backup_path)
        os.replace(temp_name, path)
    finally:
        if temp_name and os.path.exists(temp_name):
            os.unlink(temp_name)


def find_target(level1: Path, station: str, instrument: str, month: str) -> Path:
    """Prefer existing layout for station/sensor; refuse a mixed directory tree."""
    # New/current: level1/<station>/YYYY/MM/avo-<sensor>-instant.parquet
    base = station_directory(level1, station)
    direct = base / month / instrument
    # Historical: level1/<station>/avo-<sensor>/YYYY/MM/avo-instant.parquet
    sensor = instrument.removesuffix("-instant.parquet")
    nested = base / sensor / month / "avo-instant.parquet"
    direct_files = list(base.glob(f"[12][0-9][0-9][0-9]/[01][0-9]/{instrument}"))
    nested_files = list((base / sensor).glob("[12][0-9][0-9][0-9]/[01][0-9]/avo-instant.parquet"))
    if direct_files and nested_files:
        raise ValueError(f"Mixed AVO layouts for {station}/{sensor}; resolve before importing")
    return nested if nested_files else direct


def process(paths: list[Path], level1: Path, mapping, write: bool, backup_existing: bool):
    import polars as pl
    report = []
    with tempfile.TemporaryDirectory(prefix="iqair-avo-") as temp:
        tmp = Path(temp)
        counts, sources = spool_exports(paths, tmp, mapping)
        LOGGER.info("Device IDs by station: %s", {k: sorted(v) for k, v in sources.items()})
        targets = {key: find_target(level1, *key) for key in counts}
        for (station, instrument, month), raw_count in sorted(counts.items()):
            spool = spool_path(tmp, (station, instrument, month))
            new, source_duplicates = load_incoming(spool)
            target = targets[(station, instrument, month)]
            old = pl.read_parquet(target) if target.exists() else None
            merged, changes = merge_month(old, new, target)
            # We also fill entirely new columns on overlapping timestamps.
            extras = [c for c in new.columns if old is not None and c not in old.columns]
            changed = (old is None or changes["new"] > 0 or changes["filled"] > 0
                       or bool(extras))
            status = "CREATED" if old is None else ("UPDATED" if changed else "UNCHANGED")
            LOGGER.info("%s %s: raw=%d distinct=%d duplicate=%d new=%d filled=%d conflicts_kept=%d", status,
                        target, raw_count, new.height, source_duplicates, changes["new"],
                        changes["filled"], changes["ignored"])
            if write and changed:
                atomic_write(merged, target, backup_existing)
            report.append({"station": station, "instrument": instrument, "target": str(target), "status": status, "written": bool(write and changed),
                           "raw_rows": raw_count, "distinct_input_timestamps": new.height,
                           "duplicate_input_timestamps": source_duplicates,
                           "existing_rows": old.height if old is not None else 0,
                           "new_rows": changes["new"], "filled_values": changes["filled"],
                           "conflicting_non_null_values_preserved": changes["ignored"],
                           "result_rows": merged.height, "new_columns": extras})
    return report


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("inputs", nargs="*", help="Optional explicit ZIP/CSV files, directories or globs; default ROOT/level0/avo/*.zip")
    ap.add_argument("--root", required=True, type=Path, help="Path to gawkenyadata root")
    ap.add_argument("--config", default=DEFAULT_CONFIG, type=Path, help="Source deployment registry (default: gawkenya/config/avo.yml)")
    ap.add_argument("--list-sources", action="store_true", help="Inventory Sources and date ranges; no mapping or Polars needed")
    ap.add_argument("--write", action="store_true", help="Write atomically (default: read-only dry-run)")
    ap.add_argument("--backup-existing", action="store_true", help="Keep one .before-iqair.bak original snapshot")
    ap.add_argument("--report", type=Path, help="Optional JSON report")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    try:
        if args.list_sources and args.write:
            raise ValueError("--list-sources cannot be combined with --write")
        if not args.root.is_dir():
            raise ValueError(f"Data root does not exist: {args.root}")
        paths = inputs_from_patterns(args.inputs or [str(args.root / "level0" / "avo" / "*.zip")])
        if args.list_sources:
            report = inventory(paths)
            for entry in report:
                print(f"{entry['source']} | {entry['first']} – {entry['last']} | {entry['rows']:,} | {Path(entry['file']).name}::{entry['member']}")
        else:
            mapping = load_mapping(args.config)
            report = process(paths, args.root / "level1", mapping, args.write, args.backup_existing)
            LOGGER.info("%s: %d monthly partitions, %d novel observations, %d filled values", "WRITE" if args.write else "DRY RUN",
                        len(report), sum(x["new_rows"] for x in report), sum(x["filled_values"] for x in report))
        if args.report:
            args.report.parent.mkdir(parents=True, exist_ok=True)
            args.report.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    except (ValueError, OSError, TypeError, ImportError) as exc:
        ap.exit(2, f"ERROR: {exc}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
