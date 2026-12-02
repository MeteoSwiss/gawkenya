from datetime import datetime
from pathlib import Path
import csv
import sys
import zipfile
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'toolbox'))
import import_iqair_avo_raw as mod


def registry(tmp_path, contents):
    p = tmp_path / 'avo.yml'
    p.write_text(contents)
    return mod.load_mapping(p)


def example_mapping(tmp_path):
    return registry(tmp_path, '''devices:
  a:
    deployments:
      - station: buc
        instrument: avo-a
        valid_to: 2025-11-01
      - station: mgg
        instrument: avo-mogogosiek
        valid_from: 2025-11-01
  b:
    deployments:
      - station: nrb
        instrument: avo-roof
''')


def archive(tmp_path, lines):
    p = tmp_path / 'arbitrary_misleading_filename.zip'
    with zipfile.ZipFile(p, 'w') as z:
        z.writestr('raw.csv', 'Source,Datetime_start(UTC),PM2.5 (ug/m3),Pressure (pascal)\n' + lines)
    return p


def test_routing_dates_and_sources(tmp_path):
    m = example_mapping(tmp_path)
    p = archive(tmp_path, 'a,10/31/2025 23:59,15,80539\na,11/01/2025 00:00,17,80541\nb,11/01/2025 00:00,20,80541\n')
    counts, sources = mod.spool_exports([p], tmp_path / 'spool', m)
    assert counts == {('buc','avo-a-instant.parquet','2025/10'):1,
                      ('mgg','avo-mogogosiek-instant.parquet','2025/11'):1,
                      ('nrb','avo-roof-instant.parquet','2025/11'):1}
    assert sources['mgg'] == {'a'}
    with mod.spool_path(tmp_path / 'spool', ('buc','avo-a-instant.parquet','2025/10')).open() as f:
        row = next(csv.DictReader(f))
    assert row['pr'] == '805.39'
    assert row['dtm'] == '2025-10-31 23:59:00'


def test_inventory_no_config(tmp_path, capsys):
    root = tmp_path / 'data'
    incoming = root / 'level0/avo'
    incoming.mkdir(parents=True)
    p = archive(incoming, 'a,11/01/2025 00:00,17,80541\na,10/31/2025 23:59,15,80539\nb,11/01/2025 00:00,20,80541\n')
    info = mod.inventory([p])
    assert info[0]['rows'] == 2 and info[0]['first'] == '2025-10-31T23:59:00Z'
    assert mod.main(['--root', str(root), '--list-sources']) == 0
    assert 'a |' in capsys.readouterr().out
    assert not (root / 'level1').exists()


def test_unknown_source_and_uncovered_dates(tmp_path):
    m = example_mapping(tmp_path)
    p = archive(tmp_path, 'a,11/01/2025 00:00,17,80541\nunknown,11/01/2025 00:00,20,80541\n')
    with pytest.raises(ValueError, match='Unmapped.*unknown'):
        mod.spool_exports([p], tmp_path / 'spool', m)
    with pytest.raises(ValueError, match='No deployment'):
        mod.destination_for('unknown', datetime(2025, 11, 1), m)


@pytest.mark.parametrize('data,match', [
    ('devices:\n  a:\n    deployments:\n      - {station: buc, instrument: avo-a}\n      - {station: nrb, instrument: avo-b}\n','Overlapping deployment'),
    ('devices:\n  a:\n    deployments:\n      - {station: buc, instrument: avo-a}\n  b:\n    deployments:\n      - {station: buc, instrument: avo-a}\n','Overlapping assignments'),
    ('devices:\n  a: {}\n  a: {}\n','Duplicate YAML key'),
    ('devices:\n  a:\n    deployments:\n      - {station: ../buc, instrument: avo-a}\n','Invalid station'),
    ('devices:\n  a:\n    deployments:\n      - {station: buc, instrument: avo-a-instant.parquet}\n','Invalid instrument'),
])
def test_invalid_registry(tmp_path, data, match):
    with pytest.raises(ValueError, match=match):
        registry(tmp_path, data)


def test_default_cli_paths(tmp_path, monkeypatch):
    root = tmp_path / 'data'
    incoming = root / 'level0/avo'
    incoming.mkdir(parents=True)
    p = archive(incoming, 'a,11/01/2025 00:00,17,80541\n')
    example_mapping(tmp_path)
    calls = []
    def fake_process(paths, level1, mapping, write, backup):
        calls.append((paths, level1, mapping, write, backup))
        return []
    monkeypatch.setattr(mod, 'process', fake_process)
    assert mod.main(['--root', str(root), '--config', str(tmp_path/'avo.yml')]) == 0
    assert calls[0][0] == [p] and calls[0][1] == root/'level1' and calls[0][3] is False
    assert mod.DEFAULT_CONFIG == Path(mod.__file__).resolve().parents[1]/'config/avo.yml'


def test_layout(tmp_path):
    root = tmp_path / 'level1'
    name = 'avo-roof-instant.parquet'
    direct = root/'nrb/2025/11'/name
    assert mod.find_target(root,'nrb',name,'2025/11') == direct
    nested = root/'nrb/avo-roof/2025/11/avo-instant.parquet'
    nested.parent.mkdir(parents=True); nested.touch()
    assert mod.find_target(root,'nrb',name,'2025/11') == nested
    direct.parent.mkdir(parents=True); direct.touch()
    with pytest.raises(ValueError, match='Mixed'):
        mod.find_target(root,'nrb',name,'2025/11')


def test_utc_boundary():
    assert mod.utc_bound('2025-11-01T03:00:00+03:00','start') == datetime(2025,11,1)
    assert mod.parse_utc('11/01/2025 07:03') == datetime(2025,11,1,7,3)
    with pytest.raises(ValueError):
        mod.utc_bound('2025-11-01T03:00:00','start')
def test_merge_preserves_values_flags_and_is_idempotent(tmp_path):
    pl = pytest.importorskip('polars')
    dts = [datetime(2026, 1, 1, 0, i) for i in range(3)]
    old = pl.DataFrame({
        'dtm': dts[:2], 'ts': ['old0', 'old1'], 'source': ['existing', 'existing'],
        'pm25_conc': [7.0, None], 'f_pm25_conc': pl.Series([4, 2], dtype=pl.Int8),
        'pr': [806.0, 807.0],
    })
    incoming = pl.DataFrame({
        'dtm': dts, 'ts': ['new0', 'new1', 'new2'], 'source': ['raw'] * 3,
        'pm25_conc': [9.0, 5.0, 6.0], 'pr': [809.0, None, 810.0],
        'slot1_pm25_conc': [8.0, 4.0, 5.0],
    })
    merged, report = mod.merge_month(old, incoming, tmp_path / 'example.parquet')
    assert report['new'] == 1
    assert report['filled'] == 1
    assert merged['pm25_conc'].to_list() == [7.0, 5.0, 6.0]
    assert merged['f_pm25_conc'].to_list() == [4, 2, 0]
    assert merged['source'].to_list() == ['existing', 'existing', 'raw']
    assert merged['slot1_pm25_conc'].to_list() == [8.0, 4.0, 5.0]
    twice, r2 = mod.merge_month(merged, incoming, tmp_path / 'example.parquet')
    assert r2['new'] == 0 and r2['filled'] == 0
    assert twice.equals(merged)


def test_duplicate_export_selects_complete_record(tmp_path):
    pl = pytest.importorskip('polars')
    f = tmp_path / 'month.csv'
    with f.open('w', newline='') as stream:
        wr = csv.writer(stream)
        wr.writerow(mod.ALL_COLUMNS)
        first = {c: '' for c in mod.ALL_COLUMNS}
        first.update(dtm='2026-01-01 12:00:00', ts='2026-01-01T12:00:00Z',
                     source='x', pm25_conc='10', pr='800')
        second = dict(first, pm25_conc='20', pr='')
        for d in (first, second):
            wr.writerow([d[c] for c in mod.ALL_COLUMNS])
    df, dupes = mod.load_incoming(f)
    assert dupes == 1
    assert df.height == 1
    assert df['pm25_conc'][0] == 10
    assert df['pr'][0] == 800


