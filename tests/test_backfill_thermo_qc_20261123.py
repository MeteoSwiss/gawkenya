"""Verify backfill uses the revised shared decoder across models and stations."""

import polars as pl

from housekeeping.backfill_thermo_flags import reflag_thermo


def test_reflag_49i_and_preserve_manual_qc() -> None:
    source = pl.DataFrame({
        "o3": [11.0, 12.0, 13.0, 14.0],
        "flags": ["0C105000", "0C005002", "0C004002", "0C000002"],
        "f_o3": pl.Series([None, 0, 3, None], dtype=pl.Int8),
    })
    changed, _ = reflag_thermo(source, "49i")
    assert changed["f_o3"].to_list() == [0, 2, 3, 2]
    assert changed["o3"].to_list() == source["o3"].to_list()
    assert changed["flags"].to_list() == source["flags"].to_list()
    _, again = reflag_thermo(changed, "49i")
    assert again.changed_flags == 0


def test_ozonator_bit_does_not_override_nonzero_qc() -> None:
    source = pl.DataFrame({
        "o3": [33.0, 34.0],
        "flags": ["0C105000", "0C005002"],
        "f_o3": pl.Series([2, 3], dtype=pl.Int8),
    })
    changed, _ = reflag_thermo(source, "49i")
    assert changed["f_o3"].to_list() == [2, 3]


def test_reflag_49c_model_specific() -> None:
    source = pl.DataFrame({"o3": [11.0], "flags": ["1C000000"]})
    changed, _ = reflag_thermo(source, "tei49c")
    assert changed["f_o3"].to_list() == [0]


def test_opt_in_migration_repairs_previous_invalid_ozonator_flag() -> None:
    source = pl.DataFrame({
        "o3": [12.0, 13.0, 14.0, 15.0],
        "flags": ["0C105000", "0C105002", "0C005000", "0C105001"],
        "f_o3": pl.Series([1, 1, 1, 1], dtype=pl.Int8),
    })
    normal, _ = reflag_thermo(source, "49i")
    assert normal["f_o3"].to_list() == [1, 1, 1, 1]
    repaired, _ = reflag_thermo(source, "49i", repair_previous_ozonator_invalid=True)
    # Only previously ozonator-on INVALID with new valid/uncertain decoding.
    assert repaired["f_o3"].to_list() == [0, 2, 1, 1]
