from datetime import datetime, timezone
import math
from pathlib import Path

import polars as pl
import pytest

from compile_level1_to_level2_files import build_aggregate_dataframe, load_station_config

COLUMNS = ('2450000', '2525000', '2635000', '2450090', '2525090', '2635090')
CONFIG = '''level2:
  station: mkn
  timezone: UTC
  instruments:
    ne300:
      columns: ["2450000", "2525000", "2635000", "2450090", "2525090", "2635090"]
      ne300_truncation_correction:
        operation_column: "4035"
        blue:  {wavelength_nm: 450, scattering: "2450000", backscatter: "2450090", a: 1.455, b: -0.189, backscatter_factor: 0.963}
        green: {wavelength_nm: 525, scattering: "2525000", backscatter: "2525090", a: 1.434, b: -0.176, backscatter_factor: 0.971}
        red:   {wavelength_nm: 635, scattering: "2635000", backscatter: "2635090", a: 1.403, b: -0.156, backscatter_factor: 0.968}
'''


def load(tmp_path, text=CONFIG):
    path = tmp_path / 'config.yml'
    path.write_text(text)
    return load_station_config(path)


def aggregate(tmp_path, rows, frequency='hourly', config_text=CONFIG):
    config = load(tmp_path, config_text)
    source = tmp_path / 'ne300.parquet'
    pl.DataFrame(rows).write_parquet(source)
    return build_aggregate_dataframe([source], config.defaults, config.instruments['ne300'], frequency)


def row(hour, minute, vals, *, state=0, flag=0):
    return {'dtm': datetime(2026, 1, 1, hour, minute, tzinfo=timezone.utc), '4035': state,
            **dict(zip(COLUMNS, vals, strict=True)), **{f'f_{c}': flag for c in COLUMNS}}


def expected(vals):
    b, g, r, bb, bg, br = vals
    alpha = lambda x,y,lx,ly: -math.log(x/y)/math.log(lx/ly)
    return (b*(1.455-.189*alpha(b,g,450,525)),
            g*(1.434-.176*alpha(b,r,450,635)),
            r*(1.403-.156*alpha(g,r,525,635)), bb*.963, bg*.971, br*.968)


def test_hourly_mean_before_correction_and_exclusion(tmp_path):
    a = (100., 90., 80., 10., 9., 8.)
    b = (200., 100., 90., 30., 20., 10.)
    bad = (999.,)*6
    rows = [row(0,0,a), row(0,1,b,flag=None)]
    rows += [row(0, i+2, bad, state=s, flag=None) for i,s in enumerate((1,2,3,4,5,6,7,None))]
    rows += [row(0,20+i,bad,flag=f) for i,f in enumerate((1,2,3,4,5,6))]
    out = aggregate(tmp_path, rows)
    means = tuple((x+y)/2 for x,y in zip(a,b))
    for c, e in zip(COLUMNS,expected(means)):
        assert out[c][0] == pytest.approx(e)
        assert out[f'n_{c}'][0] == 2
    assert out[COLUMNS[0]][0] != pytest.approx((expected(a)[0]+expected(b)[0])/2)


def test_nonpositive_scattering_and_nonfinite_values(tmp_path):
    vals = (0., 90., 80., -1., float('nan'), 8.)
    out = aggregate(tmp_path, [row(0,0,vals)])
    assert out['2450000'][0] is None
    assert out['2525000'][0] is None
    assert out['2635000'][0] == pytest.approx(80*(1.403-.156*(-math.log(90/80)/math.log(525/635))))
    assert out['2450090'][0] == pytest.approx(-.963)
    assert out['2525090'][0] is None
    assert out['n_2525090'][0] == 0
    assert out['n_2450000'][0] == 1  # admitted raw value, no valid correction


def test_all_calibration_hour(tmp_path):
    out = aggregate(tmp_path, [row(0,0,(100.,)*6,state=4,flag=None)])
    assert all(out[c][0] is None and out[f'n_{c}'][0] == 0 for c in COLUMNS)


@pytest.mark.parametrize('frequency', ['daily','monthly'])
def test_rollup_uses_corrected_hours_unweighted(tmp_path, frequency):
    a = (100., 90., 80., 10., 9., 8.)
    b = (200., 100., 90., 30., 20., 10.)
    rows = [row(0,0,a), row(0,1,a), row(1,0,b), row(2,0,(0.,)*6)]
    out = aggregate(tmp_path, rows, frequency)
    for c, x, y in zip(COLUMNS,expected(a),expected(b)):
        if c in COLUMNS[:3]:
            assert out[c][0] == pytest.approx((x+y)/2)
            assert out[f'n_{c}'][0] == 3
        else:
            assert out[c][0] == pytest.approx((x+y)/3)
            assert out[f'n_{c}'][0] == 4


def test_no_second_stp_correction_and_bad_config(tmp_path):
    from compile_level1_to_level2_files import ConfigError
    with pytest.raises(ConfigError, match='wavelength'):
        load(tmp_path, CONFIG.replace('wavelength_nm: 450', 'wavelength_nm: 700'))


def test_missing_operation_fails_closed(tmp_path):
    from compile_level1_to_level2_files import ConfigError
    data = row(0,0,(100.,)*6)
    del data['4035']
    with pytest.raises(ConfigError, match='4035'):
        aggregate(tmp_path,[data])


def test_nonpositive_factor_is_missing(tmp_path):
    out = aggregate(tmp_path, [row(0,0,(1000., 1., 1., 1., 1., 1.))])
    assert out['2450000'][0] is None
    assert out['2525000'][0] is None
    assert out['2635000'][0] == pytest.approx(1.403)


def test_strict_flag_policy(tmp_path):
    cfg = CONFIG.replace('  timezone: UTC', '  timezone: UTC\n  accept_null_flags: false')
    out = aggregate(tmp_path,[row(0,0,(100.,)*6,flag=None)],config_text=cfg)
    assert all(out[c][0] is None and out[f'n_{c}'][0] == 0 for c in COLUMNS)
