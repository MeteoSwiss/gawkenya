"""Station-neutral Thermo automatic QC (requires Polars)."""

from pathlib import Path

import polars as pl
import pytest

from processing.thermo import Thermo


def _modern(path: Path, words: list[str], *, existing: list[str] | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    cols = ["dtm", "o3", "flags"] + (["f_o3"] if existing is not None else [])
    rows = []
    for n, word in enumerate(words):
        fields = [f"2026-11-23T00:{n:02}:00Z", "23.5", word]
        if existing is not None:
            fields.append(existing[n])
        rows.append(",".join(fields))
    path.write_text(",".join(cols) + "\n" + "\n".join(rows) + "\n", encoding="utf-8")


@pytest.mark.parametrize("station", ["mkn", "nrb", "buc"])
def test_49i_modern_same_flags_at_every_station(tmp_path: Path, station: str) -> None:
    path = tmp_path / station / "incoming" / "49i" / "2026" / "11" / "49i-2026112300.csv"
    values = ["0C005000", "0C000002", "0C004002", "0C005002", "0C105000"]
    _modern(path, values)
    df, error = Thermo(name="49i").extract_to_dataframe(path)
    assert error is None
    assert df["f_o3"].to_list() == [0, 2, 2, 2, 0]
    assert df["flags"].to_list() == values
    assert df["o3"].to_list() == [23.5] * len(values)
    assert df.schema["f_o3"] == pl.Int8


def test_generic_file_in_buc_49i_folder_resolves_model(tmp_path: Path) -> None:
    path = tmp_path / "buc" / "incoming" / "49i" / "2026" / "11" / "data.csv"
    _modern(path, ["0C000002", "0C105000"])
    df, error = Thermo().extract_to_dataframe(path)
    assert error is None
    assert df["f_o3"].to_list() == [2, 0]


def test_preexisting_qc_preserved_and_null_filled(tmp_path: Path) -> None:
    path = tmp_path / "nrb" / "incoming" / "49i" / "2026" / "11" / "49i-2026112300.csv"
    _modern(path, ["0C105000", "0C005002", "0C005000"], existing=["3", "", ""])
    df, error = Thermo(name="49i").extract_to_dataframe(path)
    assert error is None
    assert df["f_o3"].to_list() == [3, 2, 0]  # pre-existing nonzero manual QC is preserved


def test_49c_is_not_given_49i_ozonator_rule(tmp_path: Path) -> None:
    path = tmp_path / "mkn" / "incoming" / "49c" / "2026" / "11" / "49c-2026112300.csv"
    _modern(path, ["1C000000", "01c001405"])
    df, error = Thermo(name="49c").extract_to_dataframe(path)
    assert error is None
    assert df["f_o3"].to_list() == [0, 1]


def test_49i_legacy_buc_data(tmp_path: Path) -> None:
    folder = tmp_path / "buc" / "incoming" / "49i" / "2026" / "11"
    folder.mkdir(parents=True)
    path = folder / "tei49i-2026112301.dat"
    fields = ["pcdate", "pctime", "time", "date", "flags", "o3", "hio3", "cellai", "cellbi", "bncht", "lmpt", "o3lt", "flowa", "flowb", "pres"]
    row1 = ["2026-11-23", "00:01:00", "00:01", "11-23", "0C005002", "26.5", "26.5", "100000", "98000", "30", "55", "60", "0.6", "0.6", "760"]
    row2 = ["2026-11-23", "00:02:00", "00:02", "11-23", "0C105000", "26.7", "26.7", "100000", "98000", "30", "55", "60", "0.6", "0.6", "760"]
    path.write_text(" ".join(fields) + "\n" + " ".join(row1) + "\n" + " ".join(row2) + "\n", encoding="utf-8")
    df, error = Thermo(name="49i").extract_to_dataframe(path)
    assert error is None
    assert df["f_o3"].to_list() == [2, 0]
