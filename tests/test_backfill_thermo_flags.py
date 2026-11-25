"""Regression tests for Thermo 49C/49i historical f_o3 backfill."""
from __future__ import annotations

from pathlib import Path

import polars as pl
import pytest

from housekeeping.backfill_thermo_flags import (
    discover_files,
    main,
    model_from_path,
    process_file,
    reflag_thermo,
)


def test_missing_flags_added_for_49i() -> None:
    original = pl.DataFrame({
        "flags": ["0C105000", "0C105005", "01C105004", "garbled", None],
        "o3": [40.0, 41.0, 42.0, None, 43.0],
        "source": ["raw"] * 5,
    })
    result, info = reflag_thermo(original, "49i")
    assert info.status == "would-update"
    assert info.changed_flags == 5
    assert (info.expected_valid, info.expected_invalid, info.expected_uncertain) == (1, 1, 3)
    assert info.malformed_status == 2
    assert result["f_o3"].to_list() == [0, 1, 2, 2, 2]
    assert result.schema["f_o3"] == pl.Int8
    assert result.drop("f_o3").equals(original)
    again, second = reflag_thermo(result, "tei49i")
    assert second.changed_flags == 0
    assert again.equals(result)


def test_49c_known_flags() -> None:
    frame = pl.DataFrame({
        "flags": ["1c000000", "01c001405", "01c001401", "01C001001",
                  "01c001404", "01c001400"],
        "o3": [10.0] * 6,
    })
    updated, info = reflag_thermo(frame, "49c")
    assert updated["f_o3"].to_list() == [0, 1, 1, 1, 1, 1]
    assert info.expected_invalid == 5


def test_existing_nonzero_qc_is_protected_by_default() -> None:
    frame = pl.DataFrame({
        "flags": ["0C105005", "0C005000", "0C005002", "0C105005", "0C105000"],
        "o3": [1.0] * 5,
        "f_o3": pl.Series([0, 1, 2, 5, None], dtype=pl.Int8),
        "manual": ["keep"] * 5,
    })
    revised, info = reflag_thermo(frame, "49i")
    assert revised["f_o3"].to_list() == [1, 1, 2, 5, 0]
    assert info.changed_flags == 2
    assert info.protected_flags == 2  # both old 1 and 5 are protected
    assert revised["manual"].to_list() == frame["manual"].to_list()
    assert revised["o3"].to_list() == frame["o3"].to_list()
    forced, _ = reflag_thermo(frame, "49i", overwrite_all=True)
    assert forced["f_o3"].to_list() == [1, 0, 2, 1, 0]


def test_original_order_and_legacy_string_flags() -> None:
    frame = pl.DataFrame({
        "dtm": ["2026-01-01T02:00:00", "2026-01-01T00:00:00"],
        "o3": [27.0, 11.0],
        "flags": ["1c000000", "01c001405"],
        "f_o3": ["0", "3"],
    })
    revised, _ = reflag_thermo(frame, "tei49c")
    assert revised["f_o3"].to_list() == [0, 3]
    assert revised.schema["f_o3"] == pl.Int8
    assert revised["dtm"].to_list() == frame["dtm"].to_list()


def test_string_flags_normalized_when_no_qc_values_change() -> None:
    frame = pl.DataFrame({
        "o3": [12.0, 14.0],
        "flags": ["1c000000", "01c001405"],
        "f_o3": ["0", "1"],
    })
    updated, report = reflag_thermo(frame, "49c")
    assert updated["f_o3"].to_list() == [0, 1]
    assert updated.schema["f_o3"] == pl.Int8
    assert report.changed_flags == 0
    assert report.status == "would-update"  # only the dtype changed
    again, second_report = reflag_thermo(updated, "49c")
    assert second_report.status == "unchanged"
    assert again.equals(updated)


def test_bad_old_manual_flag_is_not_silently_erased() -> None:
    frame = pl.DataFrame({"o3": [15.0], "flags": ["0C105005"], "f_o3": ["invalid label"]})
    with pytest.raises(ValueError, match="non-numeric"):
        reflag_thermo(frame, "49i")


def test_missing_measurements_or_flags_skip() -> None:
    first = pl.DataFrame({"o3": [12.0]})
    second = pl.DataFrame({"flags": ["0C105000"]})
    for frame in (first, second):
        updated, info = reflag_thermo(frame, "49i")
        assert info.status == "skipped"
        assert updated.equals(frame)


def test_readonly_backup_atomic_write_and_idempotence(tmp_path: Path) -> None:
    path = tmp_path / "tei49i.parquet"
    original = pl.DataFrame({
        "flags": ["0C105000", "0C105001"],
        "o3": [20.0, 21.0],
        "f_o3": pl.Series([0, 0], dtype=pl.Int8),
    })
    original.write_parquet(path)
    original_bytes = path.read_bytes()
    assert process_file(path).status == "would-update"
    assert path.read_bytes() == original_bytes
    written = process_file(path, write=True, backup=True)
    assert written.status == "updated"
    assert written.changed_flags == 1
    assert path.with_name("tei49i.parquet.bak").read_bytes() == original_bytes
    assert pl.read_parquet(path)["f_o3"].to_list() == [0, 1]
    assert process_file(path).status == "unchanged"


def test_existing_backup_blocks_write(tmp_path: Path) -> None:
    path = tmp_path / "49c.parquet"
    pl.DataFrame({"o3": [20.0], "flags": ["01c001405"]}).write_parquet(path)
    backup = path.with_name("49c.parquet.bak")
    backup.write_bytes(b"do-not-overwrite")
    original_bytes = path.read_bytes()
    with pytest.raises(FileExistsError):
        process_file(path, write=True, backup=True)
    assert path.read_bytes() == original_bytes
    assert backup.read_bytes() == b"do-not-overwrite"


def test_file_discovery_only_level1_names(tmp_path: Path) -> None:
    paths = [
        tmp_path / "mkn" / "2025" / "02" / "tei49i.parquet",
        tmp_path / "mkn" / "2026" / "02" / "49c.parquet",
        tmp_path / "nrb" / "2026" / "03" / "49i.parquet",
        tmp_path / "level2" / "nrb" / "49i_hourly_2026.parquet",
    ]
    for p in paths:
        p.parent.mkdir(parents=True, exist_ok=True)
        p.touch()
    assert model_from_path(paths[0]) == "49i"
    assert model_from_path(paths[3]) is None
    assert discover_files(tmp_path, instrument="49i", year=2026) == [paths[2]]
    assert len(discover_files(tmp_path)) == 3


def test_cli_dry_run_and_write(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    path = tmp_path / "mkn" / "2026" / "11" / "49c.parquet"
    path.parent.mkdir(parents=True)
    pl.DataFrame({"o3": [12.0], "flags": ["01c001405"]}).write_parquet(path)
    original = path.read_bytes()
    assert main(["--root", str(tmp_path)]) == 0
    assert path.read_bytes() == original
    assert "would-update" in capsys.readouterr().out.lower()
    assert main(["--root", str(tmp_path), "--write", "--backup"]) == 0
    assert pl.read_parquet(path)["f_o3"].to_list() == [1]
    assert path.with_name("49c.parquet.bak").exists()


def test_all_valid_records_still_add_missing_f_o3_column() -> None:
    frame = pl.DataFrame({"o3": [10.0, 11.0], "flags": ["0C105000", "0C005000"]})
    revised, report = reflag_thermo(frame, "49i")
    assert revised["f_o3"].to_list() == [0, 0]
    assert revised.schema["f_o3"] == pl.Int8
    assert report.status == "would-update"
    again, info = reflag_thermo(revised, "49i")
    assert info.status == "unchanged"
    assert again.equals(revised)


def test_ozonator_and_duplicate_timestamp_are_not_qc_inputs() -> None:
    frame = pl.DataFrame({
        "dtm": ["2026-11-23T01:00", "2026-11-23T01:00"],
        "o3": [23.0, 23.1],
        "flags": ["0C005002", "0C105002"],
    })
    revised, report = reflag_thermo(frame, "49i")
    assert revised["f_o3"].to_list() == [2, 2]
    assert revised["dtm"].to_list() == frame["dtm"].to_list()
    assert revised["o3"].to_list() == [23.0, 23.1]
    assert revised.height == frame.height
    assert report.rows == 2
