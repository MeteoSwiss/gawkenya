"""Thermo QC decoder tests. Pure Python: no Polars required."""

import pytest

from processing.thermo_flags import (
    VALID, INVALID, UNCERTAIN,
    classify_thermo_flags, decode_thermo_alarms, normalize_thermo_flags,
    thermo_ozonator_is_on,
)


@pytest.mark.parametrize("model, raw, expected", [
    # Ozonator reporting is diagnostic only: ON and OFF are QC-equivalent.
    ("49i", "0C105000", VALID),
    ("tei49i", "1C105000", VALID),
    ("49i", "0C104000", VALID),
    ("49i", "0C100000", VALID),
    ("49i", "01C105004", UNCERTAIN),
    ("49i", "0C105001", INVALID),
    ("49i", "0C105005", INVALID),
    ("49i", "0C105002", UNCERTAIN),
    ("49i", "1C105002", UNCERTAIN),
    # An isolated bench high alarm is uncertain, regardless of ozonator.
    ("49i", "0C000002", UNCERTAIN),
    ("49i", "0C004002", UNCERTAIN),
    ("49i", "0C005002", UNCERTAIN),
    ("49i", "1C005002", UNCERTAIN),
    ("49i", "0C005004", UNCERTAIN),  # bench lamp low
    ("49i", "0C005001", INVALID),  # bench low
    ("49i", "0C005005", INVALID),  # two low temperature alarms
    ("49i", "0C005006", INVALID),  # bench high plus lamp low
    ("49i", "0C005000", VALID),
    ("49i", "0C004000", VALID),
    ("49i", "0C001000", VALID),
    ("49i", "0C000000", VALID),
    ("49i", "1C000000", VALID),
    ("49i", "0C008000", INVALID),  # high intensity, not tolerated
    ("49i", "0C005100", INVALID),  # extra flow alarm
    ("49i", "0C200000", UNCERTAIN),  # non-sample operation
    ("49i", None, UNCERTAIN),
    ("49i", "garbled", UNCERTAIN),
    ("49i", "1C10500000", UNCERTAIN),
    # 49C is DIFFERENT. Existing 49C interpretation must not be changed by
    # the separate 49i ozonator mask.
    ("49c", "1C000000", VALID),
    ("tei49c", "0C000000", VALID),
    ("49c", "01c001405", INVALID),
    ("49c", "01c001401", INVALID),
    ("49c", "01c001001", INVALID),
    ("49c", "01c001404", INVALID),
    ("49c", "01c001400", INVALID),
    ("49c", "1C000004", UNCERTAIN),
])
def test_classification(model: str, raw: str | None, expected: int) -> None:
    assert classify_thermo_flags(raw, model) == expected


def test_hex_normalization() -> None:
    assert normalize_thermo_flags("01C005002") == 0x1C005002
    assert normalize_thermo_flags("0x0c005002") == 0x0C005002
    assert normalize_thermo_flags("0c005002") == 0x0C005002
    assert normalize_thermo_flags("0c00500200") is None


def test_49i_alarms() -> None:
    assert decode_thermo_alarms("0C005002", "tei49i") == {
        "bench_temperature": "high",
        "intensity_a": "low",
        "intensity_b": "low",
    }


def test_49c_alarms() -> None:
    assert decode_thermo_alarms("01c001405", "49c") == {
        "bench_temperature": "low",
        "bench_lamp_temperature": "low",
        "intensity_a": "low",
        "intensity_b": "low",
    }


def test_ozonator_status_bit_is_49i_specific() -> None:
    assert thermo_ozonator_is_on("0C105000", "49i")
    assert thermo_ozonator_is_on("1C105000", "tei49i")
    assert not thermo_ozonator_is_on("0C005002", "49i")
    # The 49C manual uses a different status word, and the 49i bit is not
    # evidence of ozonator state in that model.
    assert not thermo_ozonator_is_on("1C105000", "49c")


@pytest.mark.parametrize("suffix", [0x0000, 0x1000, 0x4000, 0x5000, 0x5002, 0x5004, 0x5001, 0x5005, 0x5006, 0x5100])
def test_ozonator_bit_never_changes_qc(suffix: int) -> None:
    without = f"{0x0C000000 | suffix:08X}"
    with_ozonator = f"{0x0C100000 | suffix:08X}"
    assert classify_thermo_flags(without, "49i") == classify_thermo_flags(with_ozonator, "49i")
