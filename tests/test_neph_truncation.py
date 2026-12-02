"""Direct tests of the scientific algorithm, without the compiler or file I/O."""
import math

import polars as pl
import pytest

from processing.neph import Neph, TruncationChannel, TruncationCorrection


CORRECTION = TruncationCorrection(
    "4035",
    (
        TruncationChannel(450, "2450000", "2450090", 1.455, -0.189, 0.963),
        TruncationChannel(525, "2525000", "2525090", 1.434, -0.176, 0.971),
        TruncationChannel(635, "2635000", "2635090", 1.403, -0.156, 0.968),
    ),
)


def test_truncation_uses_original_hourly_values_and_preserves_other_columns():
    original = pl.DataFrame({
        "2450000": [120.0], "2525000": [90.0], "2635000": [60.0],
        "2450090": [12.0], "2525090": [9.0], "2635090": [6.0],
        "n_2450000": [60], "f_2450000": [0], "other": [42],
    })
    before = original.clone()
    actual = Neph.apply_truncation_correction(original, CORRECTION)
    alpha_bg = -math.log(120 / 90) / math.log(450 / 525)
    alpha_br = -math.log(120 / 60) / math.log(450 / 635)
    alpha_gr = -math.log(90 / 60) / math.log(525 / 635)
    expected = {
        "2450000": 120 * (1.455 - .189 * alpha_bg),
        "2525000": 90 * (1.434 - .176 * alpha_br),
        "2635000": 60 * (1.403 - .156 * alpha_gr),
        "2450090": 12 * .963, "2525090": 9 * .971, "2635090": 6 * .968,
    }
    for name, value in expected.items():
        assert actual[name][0] == pytest.approx(value)
    assert actual.select("n_2450000", "f_2450000", "other").equals(
        before.select("n_2450000", "f_2450000", "other")
    )
    assert original.equals(before)


@pytest.mark.parametrize("bad", [0., -1., float("nan"), float("inf"), None])
def test_undefined_exponents_do_not_affect_independent_pairs(bad):
    frame = pl.DataFrame({
        "2450000": [bad], "2525000": [90.], "2635000": [60.],
        "2450090": [-1.], "2525090": [None], "2635090": [6.],
    })
    actual = Neph.apply_truncation_correction(frame, CORRECTION)
    assert actual["2450000"][0] is None
    assert actual["2525000"][0] is None
    alpha_gr = -math.log(90 / 60) / math.log(525 / 635)
    assert actual["2635000"][0] == pytest.approx(60 * (1.403 - .156 * alpha_gr))
    assert actual["2450090"][0] == pytest.approx(-.963)
    assert actual["2525090"][0] is None
    assert actual["2635090"][0] == pytest.approx(6 * .968)


def test_output_renames_and_missing_columns():
    names = {name: f"optical_{name}" for name in CORRECTION.source_columns}
    original = pl.DataFrame({name: [100.] for name in names.values()})
    out = Neph.apply_truncation_correction(original, CORRECTION, names)
    assert out.columns == original.columns
    assert out[names["2450000"]][0] == pytest.approx(145.5)
    with pytest.raises(ValueError, match="missing columns"):
        Neph.apply_truncation_correction(original.drop(names["2450000"]), CORRECTION, names)


def test_explicit_ambient_state_and_finite_measurement():
    df = pl.DataFrame({"state": [0., 1., 2., 3., 4., 5., 6., 7., None, .1, 0., 0.],
                       "value": [1.] * 10 + [float("nan"), None]})
    assert df.select(Neph.ambient_condition("state", "value").alias("valid"))["valid"].to_list() == [True] + [False] * 11
