from datetime import datetime, timezone, timedelta
from pathlib import Path

from toolbox.import_ne300_native_data import (
    SCATTER, SOURCE, plan_month, automatic_flags, collect_native, build_frame,
)


def sample():
    start = datetime(2024,7,13,10,0,tzinfo=timezone.utc)
    times = [start+timedelta(minutes=i) for i in range(3)]
    rows = {t: dict(dtm=t, **{k:10.0+i for k in SCATTER}, **{'4035':int(i==0), '2002':60, SOURCE:'native.txt'}) for i,t in enumerate(times)}
    return times, rows


def test_merge_preserves_manual_flags_and_recovers_missing_rows():
    t, rows = sample()
    old = {t[0]:{**{k:10.0 for k in SCATTER}, 'f_2635000':1, 'f_2525000':0},
           t[1]:{**{k:11.0 for k in SCATTER}, 'f_2635000':5}}
    edits, inserts, stats, conflicts = plan_month(old, rows, dict.fromkeys(t,2))
    assert not conflicts and stats['verified']==2 and stats['inserted']==1
    assert edits[t[0]]['4035']==1
    assert 'f_2635000' not in edits[t[0]] and edits[t[0]]['f_2525000']==2
    assert 'f_2635000' not in edits[t[1]]
    assert inserts[0]['dtm']==t[2]
    assert all(k not in edits[t[0]] for k in SCATTER)


def test_mismatch_and_unverified_month():
    t, rows = sample()
    old = {t[0]:{**{k:10.0 for k in SCATTER}, '2635000':99.0}}
    edits, inserts, stats, conflicts = plan_month(old,rows,dict.fromkeys(t,0),allow_unverified=True)
    assert not edits and not inserts and conflicts
    assert stats['unverified_insertions']==2
    assert not plan_month({},rows,dict.fromkeys(t,0))[1]
    assert len(plan_month({},rows,dict.fromkeys(t,0),allow_unverified=True)[1])==3


def test_transition_does_not_cross_gaps():
    from processing.ne300_operation_flags import flags_for_operations
    t, rows = sample()
    later = t[0]+timedelta(hours=1)
    rows = {t[0]:rows[t[0]],t[1]:rows[t[1]],later:{'4035':0}}
    result = automatic_flags(rows, flags_for_operations)
    assert result == {t[0]:2,t[1]:2,later:0}


def test_native_parser(tmp_path):
    from processing.neph import Neph
    p = tmp_path/'00230690 sample.txt'
    header = ['Date & Time','Period','Operation']+[f'Sigma 1 min Average {w}nm {k} (Mm-1)' for k in ('Fullscatter','Backscatter') for w in (635,525,450)] + ['Sample Temperature (°C)','Sample Pressure (mbar)','']
    p.write_bytes((','.join(header)+'\n13/7/2024 08:35:00,60,1,1,2,3,4,5,NaN,25,660,\n').encode('cp1252'))
    rows = Neph.read_native_export(p)
    assert rows[0]['4035']==1 and rows[0]['2002']==60
    assert rows[0]['3450000']==3 and rows[0]['3450090'] is None
    assert rows[0]['5002']==660
    assert rows[0]['dtm'].tzinfo == timezone.utc
    assert len(collect_native(tmp_path,'00230690',Neph.read_native_export))==1


def test_parquet_merge_idempotent(tmp_path):
    import polars as pl
    from toolbox.import_ne300_native_data import read_existing
    t, rows = sample()
    path = tmp_path/'ne300.parquet'
    pl.DataFrame({'dtm':[t[0]], **{k:pl.Series([10.],dtype=pl.Float32) for k in SCATTER},'f_2635000':pl.Series([1],dtype=pl.Int8),'other':['keep']}).write_parquet(path)
    df, existing = read_existing(path,pl)
    flags = dict.fromkeys(t,2)
    edits,inserts,_,_ = plan_month(existing,rows,flags)
    result = build_frame(df,existing,edits,inserts,pl)
    assert result.height==3 and result['other'].to_list()==['keep',None,None]
    assert result['f_2635000'].to_list()==[1,2,2]
    assert result.schema['2635000']==pl.Float32
    result.write_parquet(path)
    _, existing = read_existing(path,pl)
    edits,inserts,stats,conflicts = plan_month(existing,rows,flags)
    assert not edits and not inserts and not conflicts


def test_partial_descriptive_export(tmp_path):
    from processing.neph import Neph
    p = tmp_path / '00230690 sample.txt'
    p.write_bytes(('Date & Time,Period,Operation,Sigma Kalman Filtered 635nm Fullscatter (Mm-1),'
                   'Sigma Kalman Filtered 635nm Backscatter (Mm-1),Sample Temperature (°C),'
                   'Sample Pressure (mbar),Current Operation,\n'
                   '1/12/2023 12:10:00,60,0,1.325771,NaN,25.58999,1001.3,-1,\n').encode('cp1252'))
    row = Neph.read_native_export(p)[0]
    assert row['2635000'] == 1.325771 and row['2635090'] is None
    assert '3635000' not in row and row['4035'] == 0
    assert row['5001'] == 25.58999 and row['5002'] == 1001.3


def test_numeric_headers(tmp_path):
    from processing.neph import Neph
    p = tmp_path / '00230690 sample.csv'
    p.write_text('dtm,2002,4035,2635000,3635000,5001,5002\n'
                 '2024-07-13T10:00:00Z,60,0,1,2,25,660\n')
    row = Neph.read_native_export(p)[0]
    assert row['2635000'] == 1 and row['3635000'] == 2


def test_partial_merge_requires_independent_agreement():
    t = datetime(2023,12,1,12,10,tzinfo=timezone.utc)
    new = {t: {'dtm':t,'4035':0,'2002':60,'2635000':1.325771,
               '5001':25.58999,'5002':1001.3,SOURCE:'native.txt'}}
    old = {t: {'2635000':1.32577,'5001':25.58999,'5002':1001.3}}
    edits, _, stats, conflicts = plan_month(old,new,{t:0})
    assert not conflicts and stats['verified']==1 and edits[t]['4035']==0
    assert '3635000' not in edits[t]
    old[t].pop('2635000')
    assert plan_month(old,new,{t:0})[3]
