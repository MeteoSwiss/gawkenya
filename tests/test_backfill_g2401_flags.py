
"""Tests for G2401 historical flag backfilling."""

from pathlib import Path

import polars as pl

from housekeeping.backfill_g2401_flags import (
    reflag_g2401,
    process_file,
)


def sample() -> pl.DataFrame:
    return pl.DataFrame({
        "dtm": [1, 2, 3, 4, 5],
        "solenoid_valves": [0, 1, 2, None, -1],
        "CO2_dry_sync": [410., 411., 412., 413., 414.],
        "CH4_dry_sync": [1.8, 1.9, 2.0, 2.1, 2.2],
        "DATE": ["2026-11-11"] * 5,
        "f_CO2_dry_sync": pl.Series(
            [None, 1, 0, None, 6],
            dtype=pl.Int8,
        ),
        "source": ["test"] * 5,
    })


def test_fill_missing_flags_and_preserve_manual():
    original = sample()
    revised, info = reflag_g2401(original)

    assert info.status == "would-update"
    assert info.applicable_rows == 3
    assert info.changed_flags == 4
    assert info.preserved_conflicts == 2

    assert revised["f_CO2_dry_sync"].to_list() == [
        0, 1, 0, None, 6
    ]
    assert revised["f_CH4_dry_sync"].to_list() == [
        0, 4, 2, None, None
    ]

    assert revised["CO2_dry_sync"].equals(
        original["CO2_dry_sync"]
    )
    assert "f_solenoid_valves" not in revised.columns
    assert "f_DATE" not in revised.columns

    same, again = reflag_g2401(revised)
    assert same.equals(revised)
    assert again.status == "unchanged"
    assert again.changed_flags == 0


def test_overwrite_all_recomputes_flags():
    revised, info = reflag_g2401(
        sample(), overwrite_all=True
    )

    assert info.status == "would-update"
    assert revised["f_CO2_dry_sync"].to_list() == [
        0, 4, 2, None, 6
    ]
    assert revised["f_CH4_dry_sync"].to_list() == [
        0, 4, 2, None, None
    ]


def test_missing_state_skips():
    source = sample().drop("solenoid_valves")
    revised, info = reflag_g2401(source)

    assert info.status == "skipped"
    assert revised.equals(source)


def test_dry_run_then_write_with_backup(tmp_path: Path):
    path = tmp_path / "g2401.parquet"
    original = sample()
    original.write_parquet(path)

    assert process_file(path).status == "would-update"
    assert pl.read_parquet(path).equals(original)

    assert process_file(
        path, write=True, backup=True
    ).status == "updated"

    backup = path.with_name("g2401.parquet.bak")
    assert backup.exists()
    assert pl.read_parquet(backup).equals(original)

    assert process_file(path).status == "unchanged"
    assert pl.read_parquet(path)[
        "f_CH4_dry_sync"
    ].to_list() == [0, 4, 2, None, None]


def test_preserves_row_order():
    source = sample().reverse()
    revised, _ = reflag_g2401(source)

    assert revised["dtm"].to_list() == (
        source["dtm"].to_list()
    )


def test_cli_only_targets_g2401(tmp_path: Path):
    from housekeeping.backfill_g2401_flags import main

    station = tmp_path / "mkn" / "2026" / "11"
    station.mkdir(parents=True)

    good = station / "g2401.parquet"
    other = station / "ae33.parquet"

    sample().write_parquet(good)
    sample().write_parquet(other)

    assert main(["--root", str(tmp_path)]) == 0
    assert pl.read_parquet(good).equals(sample())
    assert pl.read_parquet(other).equals(sample())
