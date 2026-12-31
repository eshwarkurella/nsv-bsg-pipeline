"""
DQ checks: does the silver output reproduce D2?  5 checks per UPC, all lanes together:

  1 roughness value    BI per lane and block           D2 'Comparison as per CA' vs master_roughness_as_per_ca
  2 roughness breach   breach flag per lane and block  (catches a wrong limit)
  3 rutting value      rut depth per lane and block    D2 'Comparison as per CA' vs master_rutting_as_per_ca
  4 rutting breach     breach flag per lane and block
  5 pothole area       area per lane per 100 m         D2 'Potholes' vs master_pothole

PASS     EVERY lane matches at least config.DQ_PASS_PCT (98) % of its D2 rows (values rounded to DQ_ROUND_DECIMALS)
FAIL     a lane below that, no CA limit in D2 (breach), or a D2 pothole sheet that cannot be read
NOT RUN  nothing to compare: no D2 CA sheet / values, D2 CA sheet in another layout, nothing measured in D4, table not built in this run

The block is the CA reporting interval of the defect (hierarchy.ca_interval, the same as the silver table), not the length
of the D2 rows: a sheet with 50 m rows can hold 100 m values (one value per two rows, the second row is blank).
D2 breach: 'Current Cycle | L1 Rut Depth' (0 / 1 per lane); a D2 without these columns: 'Failing Lanes' (Yes / No per
block) vs any silver lane of the block. IRC is not compared (the KPIs use the CA limits only).

Writes  <UPC output>/dq/dq_summary.csv     one row per check; 'note' has the match of every lane
        <UPC output>/dq/dq_mismatches.csv  every D2 row that did not match (lane, bin, D2 value, silver value, reason)
Run alone (after the tables were written):  python validation/dq_checks.py
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import numpy as np
import pandas as pd

import config
from common import files as storage
from common.utils import pick, num, parse_chainage, norm_name

# defect → (D2 value group, D2 breach flag 'Current Cycle | L1 <...>', D2 'Failing Lanes' group, silver column)
DEFECTS = {'roughness': ('roughness bi', 'lane roughness bi', 'roughness', 'roughness_bi'),
           'rutting': ('rut depth', 'rut depth', 'rutting', 'metric_value')}
TABLES = {'child_roughness_as_per_ca': 'master_roughness_as_per_ca', 'child_rutting_as_per_ca': 'master_rutting_as_per_ca',
          'master_pothole': 'master_pothole'}                      # key in the run → file in dlm_kpi_new

_HALF_STEP = 0.5 / 10 ** config.DQ_ROUND_DECIMALS


def r2(s):
    f = 10 ** config.DQ_ROUND_DECIMALS
    return np.floor(num(s) * f + 0.5 + 1e-9) / f


def _load_outputs(prj, tables):
    """Tables of this run; without them (run alone) the written files."""
    out = {}
    for key, name in TABLES.items():
        if tables is not None:
            df = tables.get(key)
        else:
            f = os.path.join(prj.out_dir, config.HIERARCHY_FOLDER, f'{name}.parquet')
            df = pd.read_parquet(storage.source(f)) if storage.exists(f) else None
        if df is not None and (len(df) or key == 'master_pothole'):  # no pothole built: D2 potholes are mismatches
            out[key] = df
    return out


def _result(check, defect, level='-', lanes=None, status=None, note=''):
    """Summary row. lanes = {lane: (D2 rows, matched)}: PASS when every lane reaches DQ_PASS_PCT."""
    lanes = {k: v for k, v in (lanes or {}).items() if v[0]}
    n, ok = sum(v[0] for v in lanes.values()), sum(v[1] for v in lanes.values())
    bad = [k for k, (t, m) in lanes.items() if 100.0 * m / t < config.DQ_PASS_PCT]
    status = status or ('NOT RUN' if not lanes else 'FAIL' if bad else 'PASS')
    per_lane = ', '.join(f'{k} {m}/{t}' for k, (t, m) in lanes.items())
    return {'check': check, 'defect': defect, 'level': level, 'd2_rows': n, 'matched': ok, 'mismatched': n - ok,
            'match_%': round(100.0 * ok / n, 1) if n else None, 'status': status, 'failed_lanes': ', '.join(bad),
            'note': '; '.join(x for x in (note, per_lane) if x)}


def _compare(j, ok, lanes, mism, check, defect, lane, level, reason):
    """Count one lane and keep its rows that differ. j: bin, d2, silver."""
    lanes[lane] = (len(j), int(ok.sum()))
    for _, r in j[~ok].iterrows():
        missing = pd.isna(r['silver'])
        both = not missing and check != 'breach'
        mism.append({'check': check, 'defect': defect, 'lane': lane, 'level': level, 'bin_start': int(r['bin']),
                     'd2_value': r['d2'], 'silver_value': r['silver'],
                     'diff': abs(r['d2'] - r['silver']) if both else None,
                     'reason': 'not in silver' if missing else reason})


def _linear_checks(prj, tables, defect, mism):
    """[value row, breach row] of roughness / rutting against the D2 CA sheet."""
    from common.defects import linear_rows
    from common.hierarchy import ca_interval

    def not_run(note):
        return [_result(c, defect, status='NOT RUN', note=note) for c in ('value', 'breach')]

    measured = linear_rows(prj, defect)
    if measured.empty or not measured['metric_value'].notna().any():
        return not_run('no usable D4 measurements')
    d2, s = prj.d2_ca, tables.get(f'child_{defect}_as_per_ca')
    if d2.empty:
        return not_run("no D2 'Comparison as per CA' sheet")
    if s is None:
        return not_run(f'{defect} table not in this run')
    start_col = pick(list(d2.columns), 'chainage', 'start')
    if start_col is None:                                   # e.g. a plain sheet: Start, End, CA Limit, L1 Lane Roughness BI
        return not_run("different D2 layout: no start chainage column in 'Comparison as per CA'")

    group, flag_key, fail_group, silver_col = DEFECTS[defect]
    g, how = ca_interval(prj, defect)
    level, note = f'{g} m', '' if how.startswith('D2') else f'interval: {how}'
    names = {norm_name(c): c for c in d2.columns}
    start = parse_chainage(d2[start_col])
    bins = start // g * g
    silver = pd.DataFrame({'lane': s['lane'], 'bin': num(s['start_chainage']) // g * g, 'value': num(s[silver_col]),
                           'breach': num(s['breach_flag'])})

    values, breaches, has_value = {}, {}, pd.Series(False, index=d2.index)
    for lane in sorted(prj.d4_long['lane'].dropna().unique()):
        col = next((c for n, c in names.items() if n.startswith('current') and group in n
                    and n.endswith(f'| {lane.lower()}')), None)
        if col is None:
            continue
        ref = pd.DataFrame({'bin': bins, 'd2': num(d2[col])}).dropna()          # text, e.g. 'Under Const.': left out
        if ref.empty:
            continue
        has_value.loc[ref.index] = True
        sl = silver[silver['lane'] == lane].drop_duplicates('bin').set_index('bin')
        j = ref.join(sl['value'].rename('silver'), on='bin')
        ok = (r2(j['d2']) - r2(j['silver'])).abs() < _HALF_STEP
        _compare(j, ok, values, mism, 'value', defect, lane, level, 'value differs')
        flag = names.get(f'current cycle | {lane.lower()} {flag_key}')
        if flag is not None:
            j = pd.DataFrame({'bin': bins, 'd2': num(d2[flag])}).loc[ref.index].dropna()
            j = j.join(sl['breach'].rename('silver'), on='bin')
            _compare(j, j['d2'] == j['silver'], breaches, mism, 'breach', defect, lane, level, 'breach flag differs')

    source = ''
    fl = names.get(f'current cycle | {fail_group} | failing lanes')
    if not any(n for n, _ in breaches.values()) and fl is not None:              # no flag per lane in this D2
        source = "D2 'Failing Lanes'"
        yes = d2[fl].astype(str).str.strip().str.lower().map({'yes': 1.0, 'no': 0.0})
        j = pd.DataFrame({'bin': bins, 'd2': yes})[has_value].dropna()
        j = j.join(silver.groupby('bin')['breach'].max().rename('silver'), on='bin')
        _compare(j, j['d2'] == j['silver'], breaches, mism, 'breach', defect, 'any lane', level, 'breach flag differs')

    out = [_result('value', defect, level, values, note=note or ('' if values else 'no current-cycle values in D2'))]
    limit = prj.thr['ca'][defect]
    if limit is None:
        out.append(_result('breach', defect, level, breaches, status='FAIL',
                           note='no CA limit in D2: breach_flag is empty in silver'))
    else:
        text = f"limit {prj.thr_op('ca', defect)} {limit:g}"
        no_flags = '' if any(n for n, _ in breaches.values()) else 'no breach flags in D2'
        out.append(_result('breach', defect, level, breaches, note='; '.join(x for x in (text, source, no_flags) if x)))
    return out


def _pothole_check(prj, tables, mism):
    d2p = prj.read_first('d2', 'pothole') if prj.find_files('d2', 'pothole') else pd.DataFrame()
    if d2p.empty or 'master_pothole' not in tables:
        return _result('area', 'pothole', '100 m', status='NOT RUN',
                       note='no potholes in D2' if d2p.empty else 'master_pothole not in this run')
    pot = tables['master_pothole']                          # empty (no potholes in D4): every D2 pothole is a mismatch
    c = list(d2p.columns)
    sev_c = pick(c, 'severity')
    d = pd.DataFrame({'lane': d2p[pick(c, 'lane')].astype(str).str.strip().str.upper(),
                      'ch': parse_chainage(d2p[pick(c, 'chainage')]), 'area': num(d2p[pick(c, 'area')]),
                      'sev': d2p[sev_c].astype(str).str.lower() if sev_c else ''})
    excl = d['sev'].apply(lambda v: any(x in v for x in config.DQ_POTHOLE_EXCLUDE_SEVERITY))
    d = d[~excl].dropna(subset=['ch', 'area'])
    # If silver severities are D2 severities (NHAI One: Moderate / High), compare only those D2 rows
    sil_sev = set(pot['severity'].dropna().astype(str).str.lower()) if 'severity' in pot else set()
    common = sil_sev & set(d['sev'])
    note = ''
    if common:
        d = d[d['sev'].isin(common)]
        note = f"D2 severity {'/'.join(sorted(common))} only"
    elif pot.empty:                                         # D4 may leave Low potholes out (NHAI One: Moderate / High)
        d = d[~d['sev'].str.contains('low')]
        note = 'D2 severity Low left out'
    d['bin'] = (d['ch'] // 100 * 100).astype('int64')
    ref = d.groupby(['lane', 'bin'])['area'].sum()
    if pot.empty:
        sil = pd.Series(dtype=float)
    else:
        # same exclusion on the silver side (Delamination rows are kept in master_pothole with breach_flag 0)
        ps = pot['severity'].fillna('').astype(str).str.lower() if 'severity' in pot else pd.Series('', index=pot.index)
        pot = pot[~ps.apply(lambda v: any(x in v for x in config.DQ_POTHOLE_EXCLUDE_SEVERITY))]
        sil = (pot.assign(bin=pot['start_chainage'].astype('int64') // 100 * 100)
               .groupby(['lane', 'bin'])['area_sqm'].sum())
    lanes = {}
    for lane in sorted(ref.index.get_level_values(0).unique()):
        s = sil.loc[lane] if lane in sil.index.get_level_values(0) else pd.Series(dtype=float)
        j = pd.DataFrame({'d2': ref.loc[lane]}).join(s.rename('silver'), how='left').rename_axis('bin').reset_index()
        ok = (r2(j['d2']) - r2(j['silver'].fillna(0))).abs() < _HALF_STEP
        _compare(j, ok, lanes, mism, 'area', 'pothole', lane, '100 m', 'area differs')
    return _result('area', 'pothole', '100 m', lanes, note=note)


def run_dq(prj, tables=None):
    tables, mism = _load_outputs(prj, tables), []
    rows = [r for defect in DEFECTS for r in _linear_checks(prj, tables, defect, mism)]
    # potholes: a D2 sheet that cannot be compared is a FAIL of this check, never a crash of the DQ
    try:
        rows.append(_pothole_check(prj, tables, mism))
    except Exception as e:
        rows.append(_result('area', 'pothole', '100 m', status='FAIL',
                            note=f'D2 pothole sheet not comparable: {type(e).__name__}: {e}'))
    res = pd.DataFrame(rows)
    res.insert(0, 'upc', prj.upc)
    out = os.path.join(prj.out_dir, 'dq')
    storage.makedirs(out)
    storage.save_csv(res, os.path.join(out, 'dq_summary.csv'))
    m = pd.DataFrame(mism, columns=['check', 'defect', 'lane', 'level', 'bin_start', 'd2_value', 'silver_value', 'diff',
                                    'reason'])
    m.insert(0, 'upc', prj.upc)
    storage.save_csv(m, os.path.join(out, 'dq_mismatches.csv'))

    judged = res[res['status'].isin(['PASS', 'FAIL'])]
    n_pass = int((judged['status'] == 'PASS').sum())
    print(f"\nDQ vs D2 (pass: every lane ≥ {config.DQ_PASS_PCT:.0f}% of D2 rows): {n_pass}/{len(judged)} checks PASS"
          + (f" ({len(res) - len(judged)} not run)" if len(res) > len(judged) else ""))
    print(res[['defect', 'check', 'level', 'd2_rows', 'matched', 'match_%', 'status']].to_string(index=False))
    for _, r in res[res['status'] != 'PASS'].iterrows():
        print(f"  {r['status']} {r['defect']} {r['check']}: {r['note']}")
    print(f"  details: {os.path.join(out, 'dq_summary.csv')} + dq_mismatches.csv ({len(m):,} rows)")
    return res


if __name__ == '__main__':
    from common.output import parse_args, make_project
    run_dq(make_project(parse_args()))
