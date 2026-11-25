"""Check that both Thermo generations gain f_o3 during extraction."""

import pytest

from processing.thermo import Thermo


@pytest.mark.parametrize(
    "model, flags, expected",
    [
        ("49i", ("0C005000", "0C005002", "0C105000"), (0, 2, 0)),
        ("49c", ("1c000000", "01c001405", "01c001400"), (0, 1, 1)),
    ],
)
def test_modern_thermo_extracts_o3_autoflags(tmp_path, model, flags, expected):
    path = tmp_path / f"tei{model}-20261114.csv"
    header = "dtm,time,date,o3,flags,hio3,cellai,cellbi,bncht,lmpt,o3lt,flowa,flowb,pres"
    rows = [
        ",".join(
            [
                f"2026-11-14T00:0{i}:00Z", "00:00", "2026-11-14", "40.5",
                word, "", "100000", "99000", "30.0", "55.0", "0.0",
                "0.6", "0.6", "760.0",
            ]
        )
        for i, word in enumerate(flags)
    ]
    path.write_text("\n".join([header, *rows]) + "\n", encoding="utf-8")
    df, error = Thermo(name=model).extract_to_dataframe(path)
    assert error is None
    assert df["flags"].to_list() == list(flags)
    assert df["f_o3"].to_list() == list(expected)
    assert df["o3"].to_list() == [40.5] * 3
