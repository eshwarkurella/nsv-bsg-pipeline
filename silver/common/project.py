"""
Everything about ONE project (UPC): where its files are, reading D1–D4, the tracker,
the D2 threshold JSON, thresholds, survey date and reporting interval.
Loaded once and shared by all tables.

Sections
  1. D4 defect report reader     (wide sheet, one column per lane → one row per lane per 10 m)
  2. Tracker reader              (NSV Activity Tracker row of this UPC)
  3. D2 threshold JSON reader    (bronze meta: Inputs (Thresholds) + data dictionary)
  4. Threshold resolution        (D2 json → D2 data dictionary → D2 limit column → defect_rules.json)
  5. Project class               (file discovery by name, then by content; cached data)
"""
import copy
import json
import os
import re
from datetime import datetime
from functools import cached_property

import numpy as np
import pandas as pd

import config
from common import files as storage
from common.utils import pick, num, parse_chainage, clean_text, norm_name, standardize_nh


# ═════════════════════════════════════════════════════════════════════════════
# 1. D4 defect report reader
# ═════════════════════════════════════════════════════════════════════════════
_LANE_AT_END = re.compile(r'(?:^|[^a-z0-9])([lr][1-8])\s*$')
_LANE_AT_START = re.compile(r'^([lr][1-8])(?:[^a-z0-9]|$)')

# Checked in order; first match wins (visual-condition rules come first)
METRIC_RULES = [
    ('vc_rough_ca',  lambda n: 'visual' in n and 'rough' in n and '(ca)' in n),
    ('vc_rough_irc', lambda n: 'visual' in n and 'rough' in n and '(irc)' in n),
    ('vc_rut_ca',    lambda n: 'visual' in n and 'rut' in n and '(ca)' in n),
    ('vc_rut_irc',   lambda n: 'visual' in n and 'rut' in n and '(irc)' in n),
    ('vc_pot_ca',    lambda n: 'visual' in n and 'pothole' in n and '(ca)' in n),
    ('vc_pot_irc',   lambda n: 'visual' in n and 'pothole' in n and '(irc)' in n),
    ('vc_crack_ca',  lambda n: 'visual' in n and 'crack' in n and '(ca)' in n),
    ('vc_crack_irc', lambda n: 'visual' in n and 'crack' in n and '(irc)' in n),
    ('vc_rav_ca',    lambda n: 'visual' in n and 'ravel' in n and '(ca)' in n),
    ('vc_rav_irc',   lambda n: 'visual' in n and 'ravel' in n and '(irc)' in n),
    # D4 bronze names (one column per lane, text values → numbers via num()):
    #   'Roughness BI @ 10 mtr | L1' … '| R4'  → bi   (used only when IRI is blank)
    #   'Roughness IRI @ 10 mtr | L1' … '| R4' → iri  (BI = 630 × IRI^1.12)
    ('bi',           lambda n: 'roughness bi' in n),
    ('iri',          lambda n: 'roughness iri' in n),
    ('rut',          lambda n: 'rut depth' in n),
    ('crack_pct',    lambda n: 'crack' in n and '%' in n),
    ('crack_sqm',    lambda n: 'crack' in n and 'sq' in n),
    ('rav_area',     lambda n: 'ravel' in n and 'visual' not in n),      # never a Visual Condition column
    ('patch_area',   lambda n: 'patch' in n and 'visual' not in n),
    ('pothole_area', lambda n: 'pothole' in n and 'area' in n),
]
TEXT_METRICS = {k for k, _ in METRIC_RULES if k.startswith('vc_')}
GEO_RULES = [('start_lat',  lambda n: 'start' in n and 'lat' in n),
             ('start_long', lambda n: 'start' in n and 'lon' in n),
             ('end_lat',    lambda n: 'end' in n and 'lat' in n),
             ('end_long',   lambda n: 'end' in n and 'lon' in n)]


def vc_label(s):
    """D4 Visual Condition text; a whole number 1–5 becomes its label (config.D4_VC_NUMBER_LABELS).
       Returns (labels, number of cells converted)."""
    t = clean_text(s)
    n = 0

    def one(v):
        nonlocal n
        if v is None:
            return None
        try:
            k = float(v)
        except (TypeError, ValueError):
            return v
        if np.isfinite(k) and k == int(k) and int(k) in config.D4_VC_NUMBER_LABELS:
            n += 1
            return config.D4_VC_NUMBER_LABELS[int(k)]
        return v
    return t.map(one), n


# D4 Data Sheet 'Flexible/Rigid (LHS / RHS)' -> the pavement names used everywhere (gold KEEP_PAVEMENT_TYPES).
# Field description of the NHAI One format: '1 for Flexible, 2 for Rigid'. Other text goes through
# road.PAVEMENT_STANDARD (Asphalt / CC spellings); anything else (UC, blank, ...) -> None.
D4_PAVEMENT_TYPES = {'flexible': 'Asphalt', 'rigid': 'Cement Concrete', '1': 'Asphalt', '2': 'Cement Concrete',
                     '1.0': 'Asphalt', '2.0': 'Cement Concrete'}


def map_d4_pavement(s):
    from common.road import PAVEMENT_STANDARD
    def one(v):
        if v is None or (isinstance(v, float) and np.isnan(v)):
            return None
        k = str(v).strip().lower()
        return D4_PAVEMENT_TYPES.get(k) or PAVEMENT_STANDARD.get(k)
    return pd.Series(s, dtype='object').map(one)


def d4_to_long(raw):
    cols = list(raw.columns)
    start_c = pick(cols, 'chainage', 'start')
    nh_c = pick(cols, 'nh', 'number')

    lane_cols = {}
    for c in cols:
        n = norm_name(c)
        m = _LANE_AT_START.match(n)
        if m:
            f = next((f for f, rule in GEO_RULES if rule(n)), None)
            if f:
                lane_cols.setdefault(m.group(1).upper(), {})[f] = c
            continue
        m = _LANE_AT_END.search(n)
        if m:
            f = next((f for f, rule in METRIC_RULES if rule(n)), None)
            if f:
                lane_cols.setdefault(m.group(1).upper(), {})[f] = c

    start = parse_chainage(raw[start_c])
    # end chainage = start + 10 on every row (decided rule; D4 'Chainage | End' is not used)
    end = start + 10
    frames = []
    n_vc_num = 0
    for lane, fmap in sorted(lane_cols.items()):
        values = [f for f in fmap if f not in dict(GEO_RULES)]
        if not any(raw[fmap[f]].notna().any() for f in values):
            continue
        filled = pd.concat([raw[fmap[f]].notna() for f in values], axis=1).any(axis=1)
        share = float(filled.mean()) if len(filled) else 0.0
        if share < config.MIN_LANE_FILL:          # a few stray cells, not a surveyed lane
            print(f"  WARNING: D4 lane {lane} skipped — only {int(filled.sum()):,} of {len(filled):,} rows have a value "
                  f"({share:.2%} < {config.MIN_LANE_FILL:.0%})")
            continue
        part = {'lane': lane, 'start_chainage': start, 'end_chainage': end,
                'nh_number': raw[nh_c] if nh_c else None}
        for f, _ in GEO_RULES:
            part[f] = num(raw[fmap[f]]) if f in fmap else np.nan
        for f, _ in METRIC_RULES:
            if f in fmap:
                if f in TEXT_METRICS:
                    part[f], k = vc_label(raw[fmap[f]])
                    n_vc_num += k
                else:
                    part[f] = num(raw[fmap[f]])
            else:
                part[f] = None if f in TEXT_METRICS else np.nan
        frames.append(pd.DataFrame(part))
    if not frames:
        # All defect measurements may legitimately be absent. A real D4
        # lane + chainage + GPS pair still identifies the surveyed segments.
        for lane, fmap in sorted(lane_cols.items()):
            if not all(f in fmap for f in ('start_lat', 'start_long')):
                continue
            valid = start.notna() & num(raw[fmap['start_lat']]).notna() & num(raw[fmap['start_long']]).notna()
            if not valid.any() or float(valid.mean()) < config.MIN_LANE_FILL:
                continue
            part = {'lane': lane, 'start_chainage': start, 'end_chainage': end,
                    'nh_number': raw[nh_c] if nh_c else None}
            for f, _ in GEO_RULES:
                part[f] = num(raw[fmap[f]]) if f in fmap else np.nan
            for f, _ in METRIC_RULES:
                part[f] = None if f in TEXT_METRICS else np.nan
            frames.append(pd.DataFrame(part).loc[valid])
        if frames:
            print("  D4 has valid surveyed GPS/chainage but no defect measurements")
        else:
            return pd.DataFrame()
    if n_vc_num:
        print(f"  D4 Visual Condition given as numbers on {n_vc_num:,} cells → labels "
              f"({', '.join(f'{k} = {v}' for k, v in sorted(config.D4_VC_NUMBER_LABELS.items(), reverse=True))})")
    long = pd.concat(frames, ignore_index=True).dropna(subset=['start_chainage'])
    return long.sort_values(['lane', 'start_chainage'], kind='mergesort').reset_index(drop=True)


# ═════════════════════════════════════════════════════════════════════════════
# 2. Tracker reader
# ═════════════════════════════════════════════════════════════════════════════
def _parse_std(val):
    s = str(val).strip().upper() if pd.notna(val) else ""
    return 'IRC' if 'IRC' in s else ('CA' if 'CA' in s else None)


# Tracker columns are found by their HEADER NAME (row 2 of the 'Zone <zone>' sheet), never by position.
TRACKER_COLS = {
    'upc': 'UPC code as per O&M master', 'upc_survey': 'UPC as per survey conducted',
    'phase': 'Phase', 'cycle': 'Cycle', 'state': 'State', 'piu': 'PIU', 'contractor': 'Contractor/ Concessionaire',
    'ae_ie': 'AE/ IE', 'total_length_km': 'Total Length (km)', 'number_of_lanes': 'Number of lanes',
    'lane_length_km': 'Lane Length (km)', 'survey_start': 'Actual Survey Start Date',
    'survey_end': 'Actual Survey End Date', 'pavement_type': 'Type of pavement', 'pci': 'PCI',
}
# defect → its tracker interval column; the standard (CA / IRC) is the 'Reporting as per CA/IRC' column just before
TRACKER_DEFECT_COLS = {'ravelling': 'Ravelling', 'rutting': 'Rutting', 'cracking': 'Cracks', 'roughness': 'Roughness'}


def _upc_key(v):
    return re.sub(r'[^0-9a-z]', '', str(v).lower())


def load_master_project(prj):
    """{output column: value} of the UPC's row in the project master (config.MASTER_PROJECT_COLUMNS).
       Row: 'upc' equal to the UPC (any of / - _ spaces), else the UPC listed in 'alternate_upcs'.
       Missing file / UPC → every value None (the columns stay NULL), with a warning."""
    out = {c: None for c in getattr(config, 'MASTER_PROJECT_COLUMNS', {})}
    path = getattr(config, 'MASTER_PROJECT_PATH', '')
    if not path or not storage.exists(path):
        print(f"  WARNING: project master not found ({path or 'not configured'}) — "
              f"{', '.join(out)} stay NULL")
        return out
    try:
        df = pd.read_csv(storage.source(path), dtype=str, keep_default_na=False)
    except Exception as e:
        print(f"  WARNING: project master not loaded ({e}) — {', '.join(out)} stay NULL")
        return out
    want = _upc_key(prj.upc)
    row = None
    if 'upc' in df:
        hit = df[df['upc'].map(_upc_key) == want]
        if len(hit) > 1:
            distinct = hit.drop_duplicates()
            if len(distinct) > 1:
                raise ValueError(f'Project master has ambiguous UPC {prj.upc}; correct mapping before processing')
        row = hit.iloc[0] if len(hit) else None
    if row is None and 'alternate_upcs' in df:
        alt = df['alternate_upcs'].map(lambda s: {_upc_key(x) for x in re.split(r'[\n,;|]+', s) if x.strip()})
        hit = df[alt.map(lambda s: want in s)]
        if len(hit) > 1:
            distinct = hit.drop_duplicates()
            if len(distinct) > 1:
                raise ValueError(f'Project master has ambiguous UPC {prj.upc}; correct mapping before processing')
        row = hit.iloc[0] if len(hit) else None
    if row is None:
        print(f"  WARNING: UPC {prj.upc} not in project master — {', '.join(out)} stay NULL")
        return out
    for col, src in config.MASTER_PROJECT_COLUMNS.items():
        v = str(row.get(src, '')).strip() if src in row else ''
        out[col] = v or None
    missing = [c for c, v in out.items() if v is None]
    print(f"  project master: {prj.upc} found" + (f" (empty in master: {', '.join(missing)})" if missing else ""))
    return out


def load_schedule_dates(prj):
    """(start, end, note) of the survey from the WFM schedule export (config.WFM_SCHEDULE_PATH), the dates the WFM
       trigger passes: start = actual_survey_start_date, else actual_start_date; end = scheduled_date.
       Row: same upc + survey_phase + survey_cycle and a current_status of config.WFM_SCHEDULE_STATUSES (the first one
       with a row wins, as gold picks the survey_id); deleted rows are left out. Never a guess: no such row, or rows
       with different end dates → no date, and the note says why."""
    path = config.WFM_SCHEDULE_PATH
    if not storage.exists(path):
        return None, None, f"schedule file not found ({path})"
    try:
        df = (pd.read_parquet(storage.source(path)) if path.lower().endswith('.parquet')
              else pd.read_csv(storage.source(path), dtype=str, keep_default_na=False))
    except Exception as e:
        return None, None, f"schedule file not readable ({type(e).__name__}: {e})"
    missing = [c for c in ('upc', 'survey_phase', 'survey_cycle', 'current_status', 'scheduled_date') if c not in df]
    if missing:
        return None, None, f"schedule file has no column(s) {', '.join(missing)}"

    def text(col):
        return df[col].astype('string').fillna('').str.strip() if col in df else pd.Series('', index=df.index)

    def number(col):                                       # 'Phase 1' / '1.0' / 1 → 1
        return pd.to_numeric(text(col).str.extract(r'(\d+)', expand=False), errors='coerce')

    here = (text('upc').map(_upc_key).eq(_upc_key(prj.upc)) & number('survey_phase').eq(int(prj.phase))
            & number('survey_cycle').eq(int(prj.cycle)) & text('deleted_at').str.lower().isin(['', 'nat', 'nan', 'none']))
    survey = f"{prj.upc} phase {prj.phase} cycle {prj.cycle}"
    if not here.any():
        return None, None, f"no schedule row for {survey}"
    status = text('current_status')
    for want in config.WFM_SCHEDULE_STATUSES:
        hit = here & status.str.lower().eq(want.lower())
        if not hit.any():
            continue
        # the date as written: a time / time zone behind it never moves it to another day
        def dates(col):
            return read_dates(text(col)[hit].str.replace(r'^(\d{4}-\d{1,2}-\d{1,2})[T ].*$', r'\1', regex=True)
                              .replace('', pd.NA).tolist())
        ends = dates('scheduled_date')
        found = sorted(set(ends.dropna()))
        if not found:
            return None, None, f"schedule row of {survey} ('{want}') has no scheduled_date"
        if len(found) > 1:
            return None, None, (f"{survey} has '{want}' schedule rows with different scheduled_date: "
                                + ", ".join(str(d.date()) for d in found))
        starts = dates('actual_survey_start_date')
        starts = starts.fillna(dates('actual_start_date'))[ends.notna()].dropna().unique()
        start = pd.Timestamp(starts[0]).date() if len(starts) == 1 else None
        return start, found[0].date(), f"schedule row '{want}'"
    return None, None, (f"{survey} is in the schedule, but not as {' / '.join(config.WFM_SCHEDULE_STATUSES)} (status: "
                        + ", ".join(sorted(set(status[here]) - {''}) or ['empty']) + ")")


DATE_YEARS = (1900, 2100)        # a date outside these years is a typo in the delivery (e.g. '202-07-14') -> NaT


def _plausible(parsed):
    """Parsed dates -> datetime64[ns]; NaT for years outside DATE_YEARS (also those pandas cannot hold in ns)."""
    vals = [x if (x is not None and x is not pd.NaT and not pd.isna(x) and DATE_YEARS[0] <= x.year <= DATE_YEARS[1])
            else pd.NaT for x in pd.Series(parsed, dtype=object)]
    return pd.Series(pd.to_datetime(pd.Series(vals, dtype=object), errors="coerce"), dtype="datetime64[ns]")


def read_dates(values):
    """Dates from text: ISO (2026-01-10, 2026-01-10 10:00:00) read as ISO, anything else day first
       (08-01-2026, 08/01/2026 = 8 January). Unreadable or impossible (year outside DATE_YEARS, e.g. '202-07-14')
       → NaT, logged once per call."""
    s = pd.Series(values).astype("string").str.strip()
    iso = s.str.match(r"^\d{4}-\d{1,2}-\d{1,2}").fillna(False).astype(bool)
    out = pd.Series(pd.NaT, index=s.index, dtype="datetime64[ns]")
    for part, kw in ((iso, {"format": "ISO8601"}), (~iso, {"dayfirst": True, "format": "mixed"})):
        if part.any():
            parsed = pd.to_datetime(s[part], errors="coerce", **kw)
            good = _plausible(parsed)
            good.index = s[part].index
            out[part] = good
    bad = s.notna() & (s != "") & out.isna()
    if bad.any():
        print(f"  WARNING: {int(bad.sum())} date value(s) unreadable or out of {DATE_YEARS[0]}-{DATE_YEARS[1]} "
              f"→ empty, e.g. {sorted(set(s[bad].astype(str)))[:3]}")
    return out


def load_tracker_context(prj):
    """Project row of the NSV Activity Tracker (sheet 'Zone <zone>', header row 2), columns found by name.
       Row: UPC equal to 'UPC code as per O&M master' (else 'UPC as per survey conducted'; a cell may hold several
       UPCs on separate lines), same Phase + Cycle preferred. Reporting intervals are NOT taken from the tracker
       (they come from D2, see Project.d2_interval)."""
    defs = {d: {'standard': 'CA'} for d in ['ravelling', 'rutting', 'cracking', 'roughness', 'pothole']}
    ctx = {'survey_start_date': None, 'survey_end_date': None, 'piu': None, 'ae_ie': None,
           'contractor': None, 'state': None, 'pavement_type': None, 'pci': None,
           'total_length_km': None, 'number_of_lanes': None, 'lane_length_km': None,
           'defect_standards': defs, 'found': False}
    if not prj.tracker_path:
        return ctx                     # new format: no tracker — dates / standards from the data (Project.tracker_ctx)
    try:
        df = pd.read_excel(storage.source(prj.tracker_path), sheet_name=f"Zone {prj.zone}", header=1)
    except Exception as e:
        print(f"  WARNING: tracker not loaded ({e}) — standard CA and survey dates from the data")
        return ctx
    cols = {str(c).strip().lower(): c for c in df.columns}

    def col(name):
        return cols.get(name.strip().lower())

    want = _upc_key(prj.upc)
    best = None
    for key in ['upc', 'upc_survey']:
        c = col(TRACKER_COLS[key])
        if c is None:
            continue
        for _, row in df.iterrows():
            cell = row[c]
            if pd.isna(cell) or want not in {_upc_key(x) for x in re.split(r'[\n,;]+', str(cell)) if x.strip()}:
                continue
            ph = str(row[col('Phase')]).lower().replace('phase', '').strip() if col('Phase') else ''
            cy = str(row[col('Cycle')]).lower().replace('cycle', '').strip() if col('Cycle') else ''
            if ph == str(prj.phase) and cy == str(prj.cycle):
                best = row
                break
            if best is None:
                best = row
        if best is not None:
            break
    if best is None:
        print(f"  WARNING: UPC {prj.upc} not in tracker — standard CA for every defect, survey dates from the data")
        return ctx

    def val(name):
        c = col(TRACKER_COLS[name])
        return None if c is None or pd.isna(best[c]) else best[c]

    def txt(name):
        v = val(name)
        return None if v is None else str(v).strip()

    names = list(df.columns)
    ds = {}
    for d, header in TRACKER_DEFECT_COLS.items():
        c = col(header)
        i = names.index(c) if c is not None else None
        std_col = names[i - 1] if i and str(names[i - 1]).strip().lower().startswith('reporting as per') else None
        ds[d] = {'standard': (_parse_std(best[std_col]) if std_col is not None else None) or 'CA'}
    ds['pothole'] = dict(ds['cracking'])
    s0, s1 = pd.to_datetime(val('survey_start'), errors='coerce'), pd.to_datetime(val('survey_end'), errors='coerce')
    n = lambda k: (float(num(pd.Series([val(k)])).iloc[0]) if pd.notna(num(pd.Series([val(k)])).iloc[0]) else None)
    # Survey dates are NOT taken from the tracker (WFM schedule / D2 only, see
    # Project.survey_date_range); the tracker row is still used for standards and road attributes.
    if pd.notnull(s0) or pd.notnull(s1):
        print(f"  tracker: survey dates {s0} → {s1} ignored (survey dates never come from the tracker)")
    ctx.update({
        'piu': txt('piu'), 'contractor': txt('contractor'), 'ae_ie': txt('ae_ie'), 'state': txt('state'),
        'pavement_type': txt('pavement_type'), 'pci': n('pci'),
        'total_length_km': n('total_length_km'), 'lane_length_km': n('lane_length_km'),
        'number_of_lanes': int(n('number_of_lanes')) if n('number_of_lanes') is not None else None,
        'defect_standards': ds, 'found': True,
    })
    print(f"  tracker: found {prj.upc} ({txt('phase')}, {txt('cycle')}) | standards "
          + ", ".join(f"{d} {v['standard']}" for d, v in ds.items() if d != 'pothole'))
    return ctx


# ═════════════════════════════════════════════════════════════════════════════
# 3. D2 threshold JSON reader (bronze meta)
# ═════════════════════════════════════════════════════════════════════════════
DEFECT_WORDS = [('rough', 'roughness'), ('rut', 'rutting'), ('crack', 'cracking'), ('ravel', 'ravelling')]
_OPERATORS = {'>', '>=', '≥', '<', '<=', '≤'}


def _defect(text):
    t = str(text).strip().lower()
    return next((d for k, d in DEFECT_WORDS if k in t), None)


def _num(v):
    try:
        return float(str(v).replace(',', '').strip())
    except (TypeError, ValueError):
        return None


def _split_cell(ref):
    m = re.match(r'^([A-Z]+)(\d+)$', str(ref).strip().upper())
    if not m:
        return None, None
    col = 0
    for ch in m.group(1):
        col = col * 26 + (ord(ch) - 64)
    return int(m.group(2)), col


def find_meta(prj, *must):
    """Newest JSON in d2/<run>/meta whose name contains all words (MCW and SR workbook: the MCW one)."""
    d = prj.d_dirs.get('d2')
    if not d:
        return None
    meta = os.path.join(d, 'meta')
    if not storage.isdir(meta):
        return None
    hits = sorted(f for f in storage.listdir(meta) if f.endswith('.json') and all(m in f.lower() for m in must))
    used = storage.main_carriageway(hits)
    if len(used) < len(hits):
        print(f"  D2 {' '.join(must)}: main carriageway file used, not: {', '.join(h for h in hits if h not in used)}")
    hits = used
    if len(hits) > 1:
        print(f"  WARNING: {len(hits)} D2 files for {' '.join(must)}: {hits} - using {hits[-1]}")
    return os.path.join(meta, hits[-1]) if hits else None


def _block_pavement(grid, rows, hdr):
    """'Asphalt' / 'Cement Concrete' of the block whose header is row hdr, from its title in column A
       ('FLEXIBLE PAVEMENT' / 'RIGID PAVEMENT'); None without such a title."""
    for r in sorted((r for r in rows if r <= hdr), reverse=True):
        title = str(grid.get((r, 1), '')).lower()
        if _defect(title):                           # the block above starts here
            return None
        if 'flexible' in title or 'rigid' in title:
            return 'Asphalt' if 'flexible' in title else 'Cement Concrete'
    return None


def _pick_threshold(prj, std, defect, found):
    """One of the values D2 gives for a defect (found = [{value, row, pavement, ...}], in sheet order):
       the block of the road's pavement when the whole road has one pavement type, else the last one (WARNING)."""
    if len({f['value'] for f in found}) == 1:
        return found[-1]
    listed = ', '.join(f"{f['value']:g} (row {f['row']}{', ' + f['pavement'] if f['pavement'] else ''})" for f in found)
    pav = getattr(prj, 'd4_pavement', None)
    road = set(pav['pavement_type'].dropna()) if pav is not None and len(pav) else set()
    match = [f for f in found if len(road) == 1 and f['pavement'] in road]
    if len({f['value'] for f in match}) == 1:
        print(f"  {std.upper()} {defect} threshold: D2 has {listed} - the road is {match[-1]['pavement']}: "
              f"{match[-1]['value']:g}")
        return match[-1]
    print(f"  WARNING: {std.upper()} {defect} threshold is in D2 more than once: {listed}; pavement of the road: "
          f"{', '.join(sorted(road)) or 'unknown'} - using {found[-1]['value']:g}")
    return found[-1]


def read_inputs_thresholds(prj):
    """({(standard, defect): {value, operator, unit, interval_m}}, path) of the D2 'Inputs (Thresholds)' sheet.
       Hidden rows (hidden_rows of the bronze JSON) do not count when the standard has visible ones; a sheet with a
       Flexible and a Rigid block: see _pick_threshold."""
    if '_inputs_thresholds' not in prj.__dict__:
        prj.__dict__['_inputs_thresholds'] = _read_inputs_thresholds(prj)
    return prj.__dict__['_inputs_thresholds']


def _read_inputs_thresholds(prj):
    path = find_meta(prj, 'threshold', 'cells')
    if not path:
        return {}, None
    with storage.open_text(path) as f:
        data = json.load(f)
    grid = {}
    for c in data.get('cells', []):
        r, col = _split_cell(c.get('cell'))
        if r is not None and c.get('value') not in (None, ''):
            grid[(r, col)] = c['value']
    rows = sorted({r for r, _ in grid})
    hidden = set(data.get('hidden_rows') or [])

    found = {}
    for r in rows:
        label = grid.get((r, 1))                     # column A = defect name
        defect = _defect(label) if label is not None else None
        if not defect:
            continue
        # header row of this block = nearest row above that has a 'Unit' cell
        hdr = max((h for h in rows if h < r and any(str(v).strip().lower() == 'unit'
                                                     for (hr, _), v in grid.items() if hr == h)), default=None)
        if hdr is None:
            continue
        hcells = sorted((c, str(v).strip()) for (hr, c), v in grid.items() if hr == hdr)
        unit_col = next(c for c, v in hcells if v.lower() == 'unit')           # first = current cycle
        val_col = max((c for c, v in hcells if c < unit_col), default=unit_col - 1)
        int_col = next((c for c, v in hcells if c > unit_col and 'interval' in v.lower()), None)
        std_txt = grid.get((hdr, val_col), '')
        std = 'irc' if 'irc' in str(std_txt).lower() else 'ca'
        op = next((str(grid[(r, c)]).strip() for c in range(2, val_col)
                   if (r, c) in grid and str(grid[(r, c)]).strip() in _OPERATORS), None)
        value = _num(grid.get((r, val_col)))
        if value is None:
            continue
        found.setdefault((std, defect), []).append({
            'value': value, 'operator': {'≥': '>=', '≤': '<='}.get(op, op), 'unit': grid.get((r, unit_col)),
            'interval_m': _num(grid.get((r, int_col))) if int_col else None,
            'row': r, 'pavement': _block_pavement(grid, rows, hdr)})

    out = {}
    shown = {std for (std, _), fs in found.items() if any(f['row'] not in hidden for f in fs)}
    for (std, defect), fs in found.items():
        if std in shown:
            skipped = [f for f in fs if f['row'] in hidden]
            if skipped:
                print(f"  {std.upper()} {defect} threshold: hidden row(s) not used: "
                      + ', '.join(f"{f['value']:g} (row {f['row']})" for f in skipped))
            fs = [f for f in fs if f['row'] not in hidden]
        if fs:
            out[(std, defect)] = _pick_threshold(prj, std, defect, fs)
    return out, path


def read_summary_limits(prj):
    """({(standard, defect): [(limit, pavement or None)]}, path): the 'Permissible Limit' rows of the current cycle in
       the D2 'Summary' sheet ('2400mm/km', '5mm', '5%'), hidden rows only when nothing else is shown."""
    path = find_meta(prj, 'summary', 'cells')
    if not path:
        return {}, None
    with storage.open_text(path) as f:
        data = json.load(f)
    grid = {}
    for c in data.get('cells', []):
        r, col = _split_cell(c.get('cell'))
        if r is not None and c.get('value') not in (None, ''):
            grid.setdefault(r, {})[col] = c['value']
    hidden = set(data.get('hidden_rows') or [])
    found, title, header, table = {}, None, {}, ''
    for r in sorted(grid):
        label = str(grid[r].get(1, '')).strip().lower()
        columns = {col: str(v).strip().lower() for col, v in grid[r].items() if col > 1}
        if 'roughness' in columns.values():                     # header row: 'Current Cycle - Flexible' | Roughness | ..
            header, table = {c: d for c, d in columns.items() if d in ('roughness', 'rutting', 'cracking')}, label
        if label in ('contract agreement', 'irc'):
            title = 'ca' if label == 'contract agreement' else 'irc'
        elif label.startswith('permissible limit') and title and 'previous' not in table:
            pavement = 'Cement Concrete' if 'rigid' in table else 'Asphalt' if 'flexible' in table else None
            for col, d in header.items():
                m = re.match(r'[\s<>=≤≥]*(\d[\d,]*(?:\.\d+)?)', str(grid[r].get(col, '')))
                if m:
                    v = _num(m.group(1))
                    if v == 0:                                  # not filled in
                        continue
                    v = round(630.0 * v ** 1.12, 2) if d == 'roughness' and v < 100 else v      # IRI -> BI, as below
                    found.setdefault((title, d), []).append((v, pavement, r in hidden))
    return {k: [(v, p) for v, p, h in x if not h] or [(v, p) for v, p, _ in x] for k, x in found.items()}, path


def _summary_values(prj, limits, std, defect):
    """The different Summary limits of one defect; a Flexible and a Rigid table: only the one of the road's pavement."""
    pav = getattr(prj, 'd4_pavement', None)
    road = set(pav['pavement_type'].dropna()) if pav is not None and len(pav) else set()
    found = limits.get((std, defect), [])
    if len(road) == 1:
        found = [x for x in found if x[1] in road] or found
    return sorted({v for v, _ in found})


def check_summary_limits(prj):
    """The limits of the breach flags must be the 'Permissible Limit' of the D2 Summary sheet. Roughness / rutting that
       differ stop the survey (ValueError); cracking, a limit that is not in the Summary and a limit set by hand are only printed."""
    limits, path = read_summary_limits(prj)
    if not path:
        print("  WARNING: D2 has no Summary sheet - limits not checked")
        return
    same, wrong = [], []
    for std in ('ca', 'irc'):
        for d in ('roughness', 'rutting', 'cracking'):
            ours, values = prj.thr[std].get(d), _summary_values(prj, limits, std, d)
            shown = ' / '.join(f'{v:g}' for v in values)
            if not values:
                print(f"  WARNING: {std.upper()} {d} limit is not in the D2 Summary - not checked")
            elif ours is not None and any(abs(ours - v) <= 0.001 * abs(v) for v in values):
                same.append(f"{std.upper()} {d} {shown}")
            else:
                text = f"{std.upper()} {d}: Inputs (Thresholds) {'none' if ours is None else f'{ours:g}'}, Summary {shown}"
                if std == 'ca' and ca_limit_by_hand(d) is not None:
                    print(f"  WARNING: CA {d} limit set by hand {ours:g}, D2 Summary {shown}")
                elif d == 'cracking':
                    print(f"  WARNING: limit differs in D2, {text}")
                else:
                    wrong.append(text)
    if wrong:
        raise ValueError(f"D2 limits do not match: {'; '.join(wrong)} - ask the vendor which one is right")
    print(f"  Limits same in the D2 Summary: {', '.join(same) or 'none compared'}")


def read_header_thresholds(prj):
    path = find_meta(prj, 'data_dictionary')
    if not path:
        return {}, None
    with storage.open_text(path) as f:
        data = json.load(f)
    out = {}
    for sheet_key, sheet in data.items():
        std = 'irc' if 'irc' in sheet_key.lower() else 'ca' if 'ca' in sheet_key.lower() else None
        if not std:
            continue
        for col, info in (sheet.get('columns') or {}).items():
            if not str(col).lower().startswith('current cycle'):
                continue
            defect = _defect(col.split('|')[1] if '|' in col else col)
            v = next((_num(x) for x in (info or {}).values() if _num(x) is not None), None)
            if defect and v is not None and (std, defect) not in out:
                out[(std, defect)] = {'value': v}
    return out, path


# ═════════════════════════════════════════════════════════════════════════════
# 4. Threshold resolution
#    1) D2 Inputs (Thresholds) JSON  2) D2 data dictionary JSON  3) D2 limit column
#    (roughness from D2 given as IRI m/km → converted to BI mm/km)
#    CA roughness / rutting blank or 0 in 1-3 → the D2 Summary's 'Permissible Limit', and none there either →
#    config.CA_STANDARD_THRESHOLDS. No other CA defaults: not in D2 → None
#    (threshold_value / breach_flag / road_condition NULL; DQ flags it).
#    Operator from 1) ('>' = strictly greater), else '>='.
#    NSV_CA_LIMIT_ROUGHNESS (BI mm/km) / NSV_CA_LIMIT_RUTTING (mm), for one run: replaces the CA limit of D2, see ca_limit_by_hand.
# ═════════════════════════════════════════════════════════════════════════════
DEFECTS = list(config.THRESHOLD_DEFECTS)


def breach(values, threshold, operator='>='):
    """1 when the value crosses the threshold, else 0 (blank value → 0).
       No threshold (not in D2) → NaN on every row: a breach cannot be judged."""
    v = num(values)
    if threshold is None or threshold != threshold:
        return pd.Series(np.nan, index=v.index)
    hit = v > threshold if operator == '>' else v >= threshold
    return hit.fillna(False).astype(int)


def ca_limit_by_hand(defect):
    """CA limit set for this run in the environment (NSV_CA_LIMIT_ROUGHNESS / NSV_CA_LIMIT_RUTTING); None when not set.
       For a survey whose D2 has a wrong limit. Never put it in a settings file: it would count for every survey."""
    name = f'NSV_CA_LIMIT_{defect.upper()}'
    text = os.environ.get(name, '').strip() if defect in config.CA_STANDARD_THRESHOLDS else ''
    if not text:
        return None
    value = _num(text)
    if value is None or not 0 < value < float('inf'):
        raise ValueError(f"{name}={text}: not a limit")
    if defect == 'roughness' and value < 100:
        raise ValueError(f"{name}={text}: must be BI in mm/km (e.g. 2400), not IRI")
    return float(value)


def resolve_thresholds(prj):
    thr = {'ca': {d: None for d in DEFECTS}, 'irc': {d: None for d in DEFECTS}}
    src, ops, units, intervals = {}, {}, {}, {}

    def put(std, d, value, source):
        if std == 'ca' and d in config.CA_STANDARD_THRESHOLDS and value == 0:
            return                                              # 0 = not filled in, every row would be a breach
        if d in thr[std] and thr[std][d] is None and value is not None:
            thr[std][d] = float(value)
            src[(std, d)] = source

    # 1) Inputs (Thresholds) JSON
    inp, path = read_inputs_thresholds(prj)
    for (std, d), info in inp.items():
        put(std, d, info['value'], 'D2 Inputs (Thresholds) json')
        if info.get('operator'):
            ops[(std, d)] = info['operator']
        if info.get('unit'):
            units[(std, d)] = str(info['unit']).strip()
        if info.get('interval_m'):
            intervals[(std, d)] = int(info['interval_m'])

    # 2) data dictionary JSON (header row 2)
    hdr, _ = read_header_thresholds(prj)
    for (std, d), info in hdr.items():
        put(std, d, info['value'], 'D2 header row json')

    # 3) D2 limit columns
    for df, std in [(prj.d2_ca, 'ca'), (prj.d2_irc, 'irc')]:
        if df.empty:
            continue
        for c in df.columns:
            n = norm_name(c)
            if 'limit' not in n or '>' in n:
                continue
            v = num(df[c]).dropna()
            if v.empty:
                continue
            d = ('rutting' if 'rut' in n else 'cracking' if 'crack' in n else 'ravelling' if 'ravel' in n
                 else 'roughness' if ('rough' in n or 'bi' in n or 'iri' in n) else None)
            if d:
                put(std, d, v.iloc[0], 'D2 limit column')

    # 3b) roughness must be BI mm/km (metric_value is BI). A D2 roughness value given as IRI — unit m/km,
    #     or a value below 100 (BI limits are in the thousands, IRI limits are ~2–5) — is converted with the
    #     same formula: BI = 630 × IRI^1.12. The D2 value is still the source; only the unit changes.
    for std in ['ca', 'irc']:
        v = thr[std].get('roughness')
        if v is None:
            continue
        u = str(units.get((std, 'roughness')) or '').lower().replace(' ', '')
        is_iri = 'iri' in u or ('m/km' in u and 'mm/km' not in u) or v < 100
        if is_iri:
            bi = round(630.0 * v ** 1.12, 2)
            print(f"  WARNING: {std.upper()} roughness threshold from D2 = {v:g} looks like IRI (m/km) "
                  f"→ converted to BI {bi:g} mm/km")
            thr[std]['roughness'] = bi
            src[(std, 'roughness')] = f"{src.get((std, 'roughness'), 'D2')} (IRI {v:g} m/km → BI)"
            units[(std, 'roughness')] = 'mm/km'

    # 4) IRC only: no D2 IRC threshold → standard IRC threshold (D-3 SOP, config.IRC_STANDARD_THRESHOLDS).
    #    IRC breach operator = '>' unless D2 gives the operator of its own IRC threshold.
    for d in DEFECTS:
        if thr['irc'][d] is None and d in config.IRC_STANDARD_THRESHOLDS:
            thr['irc'][d] = float(config.IRC_STANDARD_THRESHOLDS[d])
            src[('irc', d)] = 'IRC standard (D-3 SOP) — not in D2'
            ops[('irc', d)] = config.IRC_DEFAULT_OPERATOR
        if thr['irc'][d] is not None and ('irc', d) not in ops:
            ops[('irc', d)] = config.IRC_DEFAULT_OPERATOR
    # 5) CA: roughness / rutting without a limit so far → the one of the D2 Summary, else the standard limit (never the
    #    IRC one); any other defect stays None (the DQ breach check FAILs)
    missing = [d for d in config.CA_STANDARD_THRESHOLDS if d in thr['ca'] and thr['ca'][d] is None]
    limits = read_summary_limits(prj)[0] if missing else {}
    for d in missing:
        shown = _summary_values(prj, limits, 'ca', d)
        if len(shown) == 1:
            v, src[('ca', d)] = shown[0], 'D2 Summary, Permissible Limit'
            print(f"  WARNING: CA {d} limit is not in D2 Inputs (Thresholds) → {v:g} of the D2 Summary used")
        else:                                   # none; several: check_summary_limits stops the survey unless one is this
            v, src[('ca', d)] = config.CA_STANDARD_THRESHOLDS[d], 'standard CA limit, not in D2'
            print(f"  WARNING: CA {d} limit is not in D2 → standard limit {v:g} used")
        thr['ca'][d] = float(v)
        ops.setdefault(('ca', d), '>')
        units[('ca', d)] = {'roughness': 'mm/km', 'rutting': 'mm'}[d]
    # 6) CA limit set by hand for this run: the last word
    for d in config.CA_STANDARD_THRESHOLDS:
        v = ca_limit_by_hand(d)
        if v is not None and d in thr['ca']:
            before = f"{thr['ca'][d]:g}, {src[('ca', d)]}"
            print(f"  WARNING: CA {d} limit set by hand → {v:g} used instead of {before}")
            thr['ca'][d], src[('ca', d)], ops[('ca', d)] = v, f'set by hand, instead of {before}', '>'
            units[('ca', d)] = {'roughness': 'mm/km', 'rutting': 'mm'}[d]
    for std in ['ca', 'irc']:
        for d in DEFECTS:
            if thr[std][d] is None:
                src[(std, d)] = 'NOT IN D2'

    return {'thr': thr, 'src': src, 'ops': ops, 'units': units, 'intervals': intervals, 'json': path}


# ═════════════════════════════════════════════════════════════════════════════
# 5. Project
# ═════════════════════════════════════════════════════════════════════════════
_EXT_RANK = {'.parquet': 0, '.csv': 1, '.xlsx': 2}


def comparison_with_columns(df):
    """D2 sheet 'Comparison with CA@100m' (one header row: 'L1 Lane Roughness BI', 'L1 Rut Depth') with the column names
       of 'Comparison as per CA' ('Current Cycle | Roughness BI | L1'), so everything after reads both the same way.
       Its crack columns are widths in mm, not the lane area % of the usual sheet: left out, with their limits."""
    names = {}
    for c in df.columns:
        n = norm_name(c)
        m = re.match(r'([lr]\d+)\b.*?\b(roughness bi|rut depth)\b', n)
        if m:
            value = {'roughness bi': 'Roughness BI', 'rut depth': 'Rut Depth'}[m.group(2)]
            name = f'Current Cycle | {value} | {m.group(1).upper()}'
            if name not in names.values():             # the sheet has more lane columns further right: the first set is the values
                names[c] = name
    return df.drop(columns=[c for c in df.columns if 'crack' in norm_name(c)]).rename(columns=names)


class Project:
    def __init__(self, project_dir=None, tracker_path=None, output_root=None, schema_workbook=None):
        self.project_dir = project_dir or config.PROJECT_DIR
        self.tracker_path = tracker_path or config.TRACKER_PATH
        self.output_root = output_root or config.OUTPUT_ROOT
        self.schema_workbook = schema_workbook if schema_workbook is not None else config.SCHEMA_WORKBOOK

        # Folder layout (bronze input = silver output): .../Zone=A/Phase=1/Cycle=1/UPC=N_01005_01009_HR
        # (the old .../zone=A/phase=1/cycle=1/N-01005-01009-HR is read too)
        p = self.project_dir.replace('\\', '/').rstrip('/')
        self.zone = (re.findall(r'zone=([A-Za-z0-9]+)', p, re.I) or ['NA'])[-1]
        self.phase = (re.findall(r'phase=(\d+)', p, re.I) or ['0'])[-1]
        self.cycle = (re.findall(r'cycle=(\d+)', p, re.I) or ['0'])[-1]
        base = re.sub(r'^upc=', '', os.path.basename(p), flags=re.I).strip().upper()
        self.upc = re.sub(r'_RCW$', '-RCW', re.sub(r'[-/\s]+', '_', base))     # N_02017_03001_RJ, N_08005_02001_WB-RCW
        self.upc_folder = self.upc.replace('_', '-')          # N-02017-03001-RJ (defect_rules.json keys)
        self.upc_slash = self.upc.replace('_', '/')           # N/02017/03001/RJ
        # every row id / parent link of the silver tables starts with this: the UPC + phase + cycle, so the ids of
        # two surveys of one road (another phase / cycle) never collide:  N_04018_05002_AP_P1C2_master_..._LHS_365000
        self.id_prefix = f"{self.upc}_P{self.phase}C{self.cycle}"

        self.run_date = datetime.today().date()
        self.run_ts = pd.Timestamp(self.run_date)
        self.now_ts = pd.Timestamp.now()
        self.out_dir = os.path.join(self.output_root, f"Zone={self.zone}", f"Phase={self.phase}",
                                    f"Cycle={self.cycle}", f"UPC={self.upc}")          # same layout as bronze
        # D1 (RAMS data) and D3 (GIS) are not used.
        self.d_dirs = {k: self._latest_run(os.path.join(self.project_dir, k)) for k in ['d2', 'd4']}
        self.sources_used = {}          # label → file actually used (printed + written to the run log)

    def describe(self):
        print(f"UPC {self.upc} | Zone={self.zone} Phase={self.phase} Cycle={self.cycle}")
        for k, v in self.d_dirs.items():
            print(f"  {k}: {v or 'MISSING'}")
        print(f"  output: {self.out_dir}")

    # ── file discovery ──────────────────────────────────────────────────────
    @staticmethod
    def _latest_run(dpath):
        if not storage.isdir(dpath):
            return None
        runs = sorted(d for d in storage.listdir(dpath) if d.startswith('run=') and storage.isdir(os.path.join(dpath, d)))
        return os.path.join(dpath, runs[-1]) if runs else dpath

    def find_files(self, dkey, *must, exclude=()):
        """Files in d2 / d4 whose name contains all `must` words; parquet preferred over csv/xlsx."""
        d = self.d_dirs.get(dkey)
        if not d or not storage.isdir(d):
            return []
        best = {}
        for f in sorted(storage.listdir(d)):
            stem, ext = os.path.splitext(f)
            fl = f.lower()
            if ext.lower() not in _EXT_RANK:
                continue
            if not all(m in fl for m in must) or any(x in fl for x in exclude):
                continue
            if stem not in best or _EXT_RANK[ext.lower()] < _EXT_RANK[os.path.splitext(best[stem])[1].lower()]:
                best[stem] = f
        names = sorted(best.values())
        return [os.path.join(d, f) for f in (storage.main_carriageway(names) if dkey == 'd2' else names)]

    @staticmethod
    def read_any(path):
        ext = os.path.splitext(path)[1].lower()
        df = (pd.read_parquet(storage.source(path)) if ext == '.parquet'
              else pd.read_csv(storage.source(path), low_memory=False) if ext == '.csv'
              else pd.read_excel(storage.source(path)))
        return df.drop(columns=[c for c in df.columns if str(c).lower() == 'source_row'])

    def read_first(self, dkey, *must, exclude=()):
        files = self.find_files(dkey, *must, exclude=exclude)
        if not files:
            print(f"  WARNING: no {dkey} file matching {must}")
            return pd.DataFrame()
        return self.read_any(files[0])

    @staticmethod
    def _columns_of(path):
        ext = os.path.splitext(path)[1].lower()
        try:
            if ext == '.parquet':
                import pyarrow.parquet as pq
                return [str(c) for c in pq.read_schema(storage.source(path)).names]
            if ext == '.csv':
                return [str(c) for c in pd.read_csv(storage.source(path), nrows=0).columns]
            return [str(c) for c in pd.read_excel(storage.source(path), nrows=0).columns]
        except Exception:
            return []

    def find_by_content(self, dkey, signature, exclude=()):
        """Files whose COLUMNS match `signature` (list of keyword groups; every group must hit one column).
        Used when the file name is not the expected one."""
        hits = []
        for f in self.find_files(dkey, exclude=exclude):
            cols = [norm_name(c) for c in self._columns_of(f)]
            if all(any(all(k in c for k in group) for c in cols) for group in signature):
                hits.append(f)
        return hits

    def locate(self, dkey, label, name_words, signature, exclude=()):
        """1) by file name words  2) by column content. Logs how the file was found."""
        files = self.find_files(dkey, *name_words, exclude=exclude)
        how = 'name'
        if not files:
            files = self.find_by_content(dkey, signature, exclude=exclude)
            how = 'content'
        if files:
            self.sources_used[label] = f"{os.path.basename(files[0])} (by {how})"
        else:
            self.sources_used[label] = 'not found'
        return files

    # ── deliverables (loaded once, on first use) ───────────────────────────
    @cached_property
    def d4_pavement(self):
        """Pavement type per D4 10 m row and side, from the D4 Data Sheet 'Flexible/Rigid (LHS)' / '(RHS)' columns:
           Flexible -> Asphalt, Rigid -> Cement Concrete (also 1 / 2, see
           D4_PAVEMENT_TYPES). LHS = L lanes (Increasing), RHS = R lanes (Decreasing).
           D4 without any pavement type -> the D1 PavementType sheet (_pavement_from_d1).
           Columns: start, end (= start + 10), nh_number, section_code, direction, pavement_type."""
        files = (self.find_files('d4', 'defect', 'report') or
                 self.locate('d4', 'D4 defect report', ('data_sheet',),
                             [('rut depth',), ('roughness',), ('@ 10 mtr',)]))
        cols_out = ['start', 'end', 'nh_number', 'section_code', 'direction', 'pavement_type']
        parts, starts = [], []
        for f in files:
            raw = self.read_any(f)
            cols = list(raw.columns)
            start_c = pick(cols, 'chainage', 'start')
            nh_c = pick(cols, 'nh', 'number')
            if start_c is None:
                continue
            start = parse_chainage(raw[start_c])
            starts.append(start)
            for side, direction in (('lhs', 'Increasing'), ('rhs', 'Decreasing')):
                c = pick(cols, 'flexible', 'rigid', side)
                if c is None:
                    continue
                parts.append(pd.DataFrame({
                    'start': start, 'end': start + 10,
                    'nh_number': raw[nh_c].map(standardize_nh) if nh_c else None,
                    'section_code': None, 'direction': direction,
                    'pavement_type': map_d4_pavement(raw[c])}))
        if not parts:
            print("  WARNING: D4 Data Sheet has no 'Flexible/Rigid (LHS)' / '(RHS)' column - no pavement type")
            return self._pavement_from_d1(starts, cols_out)
        out = pd.concat(parts, ignore_index=True).dropna(subset=['start', 'pavement_type'])
        out = out.drop_duplicates(['direction', 'start'], keep='first').sort_values(['direction', 'start'])
        counts = out.groupby(['direction', 'pavement_type']).size().to_dict()
        print(f"  D4 pavement type (Flexible/Rigid): {counts}")
        return out[cols_out].reset_index(drop=True) if len(out) else self._pavement_from_d1(starts, cols_out)

    def _pavement_from_d1(self, d4_starts, cols_out):
        """Pavement type of the D1 PavementType sheet (bronze: d4/d4_d1_pavement_type), as 10 m rows like D4's.
           Decreasing rows run from the high to the low chainage. A stretch without a type gets no row, so it takes
           the nearest one (road._sorted_interval_idx), as a gap in D4 does. Empty when there is no such sheet."""
        files = self.find_files('d4', 'd1_pavement_type')
        if not files:
            return pd.DataFrame(columns=cols_out)
        raw = self.read_any(files[0])
        a, b = parse_chainage(raw['StartChainage']), parse_chainage(raw['EndChainage'])
        d1 = pd.DataFrame({'start': np.minimum(a, b) // 10 * 10, 'end': np.maximum(a, b),
                           'direction': raw['Direction'].astype('string').str.strip().str.capitalize(),
                           'pavement_type': map_d4_pavement(raw['PavementType'])})
        d1 = d1[d1['direction'].isin(['Increasing', 'Decreasing'])].dropna()
        rows = [pd.DataFrame({'start': np.arange(r.start, r.end, 10.0), 'direction': r.direction,
                              'pavement_type': r.pavement_type}) for r in d1.itertuples()]
        if not rows:
            return pd.DataFrame(columns=cols_out)
        out = pd.concat(rows, ignore_index=True).drop_duplicates(['direction', 'start'], keep='first')
        out = out.assign(end=out['start'] + 10, nh_number=None, section_code=None).sort_values(['direction', 'start'])
        km = {k: f"{v / 100:g} km" for k, v in out.groupby(['direction', 'pavement_type']).size().items()}
        print(f"  WARNING: D4 has no pavement type -> D1 PavementType used: {km}")
        ch = pd.concat(d4_starts).dropna().drop_duplicates() // 10 * 10
        for d, g in out.groupby('direction'):
            gap = int((~ch.isin(g['start'])).sum())
            if gap:
                print(f"  WARNING: D1 has no pavement type for {gap / 100:g} km of the D4 chainages ({d}) -> the nearest one")
        return out[cols_out].reset_index(drop=True)

    @cached_property
    def d4_long(self):
        files = (self.find_files('d4', 'defect', 'report') or
                 self.locate('d4', 'D4 defect report', ('data_sheet',),
                             [('rut depth',), ('roughness',), ('@ 10 mtr',)]))
        if files:
            self.sources_used.setdefault('D4 defect report', f"{os.path.basename(files[0])} (by name)")
        if not files:
            raise FileNotFoundError("D4 10m defect report not found")
        df = pd.concat([d4_to_long(self.read_any(f)) for f in files], ignore_index=True)
        if 'lane' not in df.columns or df.empty:
            raise ValueError("D4 Data Sheet has no lane-wise columns (L1 / R1 ... chainage, GPS or measurements): "
                             "lane + chainage information is required even when no defect was measured")
        print(f"  D4 10m report: {[os.path.basename(f) for f in files]} → lanes {sorted(df['lane'].unique())}, {len(df):,} lane-rows")
        self.lane_correction_audit = None
        if getattr(config, 'LANE_CORRECTION', False):
            from common.lane_fix import correct_d4_long, summary
            df, self.lane_correction_audit = correct_d4_long(df, self.id_prefix, config.LANE_CORRECTION_PARAMS)
            print(f"  {summary(self.lane_correction_audit)}")
        return df

    @cached_property
    def potholes_src(self):
        """NHAI One pothole sheet (one row per pothole). Never the pothole IMAGE list."""
        files = self.locate('d4', 'D4 NHAI One potholes', ('nhai_one', 'pothole'),
                            [('from_ch_km',), ('area',)], exclude=('image', 'defect_report', 'data_sheet'))
        if not files:
            files = self.find_files('d4', 'pothole', exclude=('defect_report', 'data_sheet', 'image'))
        return self.read_any(files[0]) if files else pd.DataFrame()

    @cached_property
    def nsv_cracks_src(self):
        """Standalone NSV cracks sheet (one row per lane per 10 m, crack area %)."""
        files = self.locate('d4', 'D4 NSV cracks', ('nsv_cracks',), [('crack area',), ('lane',), ('chainage',)],
                            exclude=('image', 'defect_report', 'data_sheet'))
        return self.read_any(files[0]) if files else pd.DataFrame()

    @cached_property
    def crack_images_src(self):
        """D4 crack image list (one row per image: file_name, image_path, chainage, latitude, longitude)."""
        files = self.locate('d4', 'D4 crack images', ('images', 'crack'), [('file_name',), ('image_path',)],
                            exclude=('pothole',))
        return self.read_any(files[0]) if files else pd.DataFrame()

    @cached_property
    def d2_ca(self):
        files = self.find_files('d2', 'comparison_ca', exclude=('comparison_irc',)) or self.find_files('d2', 'comparison_as_per_ca')
        return self.read_any(files[0]) if files else self._comparison_with('ca')

    @cached_property
    def d2_irc(self):
        files = self.find_files('d2', 'comparison_irc') or self.find_files('d2', 'comparison_as_per_irc')
        return self.read_any(files[0]) if files else self._comparison_with('irc')

    def _comparison_with(self, std):
        """The D2 sheet 'Comparison with CA@100m' / 'IRC@100m', for a D2 without the 'as per' sheet; else empty."""
        files = self.find_files('d2', f'comparison_with_{std}')
        if not files:
            return pd.DataFrame()
        print(f"  WARNING: D2 has no 'Comparison as per {std.upper()}' sheet - {os.path.basename(files[0])} used")
        return comparison_with_columns(self.read_any(files[0]))

    @staticmethod
    def _main_nh(df, label):
        """Most frequent standardised 'NH Number' of a table (None when it has no such column / value)."""
        c = pick(list(df.columns), 'nh', 'number') if not df.empty else None
        if c is None:
            return None
        v = df[c].map(standardize_nh).dropna()
        v = v[v.astype(str).str.strip() != '']
        if v.empty:
            return None
        nh = v.mode().iloc[0]
        if v.nunique() > 1:
            print(f"  WARNING: {label} NH Number has {v.nunique()} values {sorted(v.unique())[:5]} - most frequent: {nh}")
        return nh

    @cached_property
    def nh_number(self):
        """(value, source) of the survey's NH number: master_upc_project nh_number, else the D4 Defect Report
           'NH Number', else the D2 Comparison (CA, then IRC) 'NH Number'."""
        m = standardize_nh(self.master_project.get('nh_number')) if self.master_project.get('nh_number') else None
        if m:
            return m, 'master_upc_project'
        d4 = self._main_nh(self.d4_long, 'D4 Defect Report') if not self.d4_long.empty and 'nh_number' in self.d4_long else None
        if d4:
            return d4, 'D4 Defect Report NH Number'
        for label, df in (('D2 CA', self.d2_ca), ('D2 IRC', self.d2_irc)):
            d2 = self._main_nh(df, label)
            if d2:
                return d2, f'{label} NH Number'
        return None, 'none (master / D4 / D2 have no NH number)'

    @cached_property
    def road(self):
        from common.road import RoadContext
        return RoadContext(self)

    @cached_property
    def pci_sheet_available(self):
        files = [path for path in self.find_files('d4', 'crri', 'pci')
                 if any(name in os.path.basename(path).lower()
                        for name in ('highways', 'rural_roads', 'urban_roads', '_mdr'))]
        for path in files:
            try:
                if not self.read_any(path).dropna(how='all').empty:
                    self.sources_used['PCI reference'] = os.path.basename(path)
                    return True
            except (OSError, ValueError) as exc:
                print(f"  WARNING: PCI reference unreadable: {path}: {exc}")
        self.sources_used['PCI reference'] = 'not available; PCI skipped'
        return False

    @cached_property
    def pci_lookup(self):
        from common.finalize import build_pci
        return build_pci(self)

    # ── tracker / survey date ───────────────────────────────────────────────
    @cached_property
    def _tracker_raw(self):
        return load_tracker_context(self)

    @cached_property
    def tracker_ctx(self):
        """Survey context. Survey start / end = survey_date_range ONLY (never the tracker, never D4);
           CA / IRC standard per defect from D2 (data_standards) unless a tracker row gives it."""
        ctx = copy.deepcopy(self._tracker_raw)
        start, end, how = self.survey_date_range
        ctx['survey_start_date'] = start
        ctx['survey_end_date'] = end                 # WFM schedule only (no fallback to the start date)
        if not ctx.get('found') or os.environ.get('NSV_D2_STANDARD', '').strip():
            ctx['defect_standards'] = self.data_standards
        print(f"  survey dates: {ctx['survey_start_date']} → {ctx['survey_end_date']} ({how}) | standards: "
              + ", ".join(f"{d} {v['standard']}" for d, v in ctx['defect_standards'].items()))
        return ctx

    @cached_property
    def inputs_survey_date(self):
        """(date, cell) of 'Date of Survey' in the D2 'Inputs (Thresholds)' sheet (inputs_thresholds_cells.json):
           the first filled cell right of the label in the same row. (None, None) when absent / unreadable."""
        path = find_meta(self, 'threshold', 'cells')
        if not path:
            return None, None
        with storage.open_text(path) as f:
            cells = json.load(f).get('cells', [])
        grid = {}
        for c in cells:
            r, col = _split_cell(c.get('cell'))
            if r is not None and c.get('value') not in (None, ''):
                grid[(r, col)] = (c['value'], c.get('cell'))
        for (r, col), (v, _) in sorted(grid.items()):
            if 'date of survey' in str(v).strip().lower() or 'survey date' in str(v).strip().lower():
                right = sorted((cc, vv) for (rr, cc), vv in grid.items() if rr == r and cc > col)
                if right:
                    value, cell = right[0][1]
                    d = read_dates([value]).iloc[0]
                    if pd.notna(d):
                        return d.date(), cell
                return None, None
        return None, None

    @cached_property
    def survey_date_range(self):
        """(start, end, source) of the survey:
           start = NSV_SURVEY_START_DATE (WFM schedule actual_survey_start_date, else actual_start_date), else the D2
                   'Inputs (Thresholds)' 'Date of Survey'
           end   = NSV_SURVEY_END_DATE (wfm_survey_schedule.scheduled_date) ONLY
           NSV_SURVEY_END_DATE not set (a manual run) → both are read from the schedule export
           (load_schedule_dates, config.WFM_SCHEDULE_PATH); a date that is set always wins.
           Never master_upc_project, the D2 comparison sheets, the tracker or D4.
           No end date -> detected_on missing -> Silver stops (Gold identifies a survey by its detected_on)."""
        env_start = read_dates([os.environ.get('NSV_SURVEY_START_DATE') or None]).iloc[0]
        env_end = read_dates([os.environ.get('NSV_SURVEY_END_DATE') or None]).iloc[0]
        start, how = (env_start.date(), "WFM schedule") if pd.notna(env_start) else (None, None)
        end, end_how = (env_end.date(), "WFM schedule") if pd.notna(env_end) else (None, None)
        if not os.environ.get('NSV_SURVEY_END_DATE', '').strip() and config.WFM_SCHEDULE_PATH:   # a typo is not replaced
            s, end, note = load_schedule_dates(self)
            end_how = f"WFM {note}" if end else f"none ({note})"
            if start is None and s:
                start, how = s, f"WFM {note}"
        if start is None:
            d, cell = self.inputs_survey_date
            if d:
                start, how = d, f"D2 Inputs (Thresholds) Date of Survey ({cell})"
        src = f"start: {how or 'none'}; end: {end_how or 'none (end date only from the WFM schedule)'}"
        return start, end, src

    @cached_property
    def data_standards(self):
        """CA / IRC standard per defect from D2: CA when D2 has the 'Comparison as per CA' (or 'with CA') sheet, IRC when it has
           only the IRC one, else CA."""
        std = os.environ.get('NSV_D2_STANDARD', '').strip().upper()
        if std not in ('', 'CA', 'IRC'):
            raise ValueError('NSV_D2_STANDARD must be CA or IRC')
        if std and (self.d2_ca if std == 'CA' else self.d2_irc).empty:
            raise ValueError(f'Mapped D2 {std} comparison missing or empty')
        if self.d2_ca.empty and self.d2_irc.empty:
            raise ValueError('No usable D2 CA/IRC comparison')
        std = std or ('CA' if not self.d2_ca.empty else 'IRC')
        return {d: {'standard': std} for d in ['ravelling', 'rutting', 'cracking', 'roughness', 'pothole']}

    @cached_property
    def survey_ts(self):
        """Survey date of the rows ('survey_date' column): the survey END date (= detected_on), else the start.
           Never D4 / tracker."""
        raw = self.tracker_ctx.get('survey_end_date') or self.tracker_ctx.get('survey_start_date')
        return pd.Timestamp(raw) if raw else None

    @property
    def survey_date_str(self):
        """ddmmyy used in defect_id: the survey end date (survey_ts), else the run date. Not the D4 pothole Datetime."""
        return (self.survey_ts or self.run_ts).strftime('%d%m%y')

    @property
    def display_id_date_str(self):
        """ddmmyy used in display_defect_id: the survey end date, same as defect_id."""
        return self.survey_date_str

    def threshold_name_for(self, defect):
        std = self.tracker_ctx['defect_standards'].get(defect, {}).get('standard')
        return 'As per IRC' if std == 'IRC' else 'As per CA'

    # ── thresholds / reporting interval ─────────────────────────────────────
    @cached_property
    def rules(self):
        """defect_rules.json with project_overrides[<UPC folder or UPC>] merged on top."""
        def merge(a, b):
            out = copy.deepcopy(a)
            for k, v in (b or {}).items():
                out[k] = merge(out[k], v) if isinstance(v, dict) and isinstance(out.get(k), dict) else copy.deepcopy(v)
            return out
        ov = config.DEFECT_RULES.get('project_overrides', {})
        o = ov.get(self.upc_folder) or ov.get(self.upc)
        if o:
            print(f"  defect_rules.json: project override applied for {self.upc_folder}")
        return merge(config.DEFECT_RULES, o)

    @cached_property
    def _thr_info(self):
        return resolve_thresholds(self)

    @property
    def thr(self):
        """{'ca': {defect: value}, 'irc': {...}} — see common/thresholds.py for the source order."""
        return self._thr_info['thr']

    @property
    def thr_src(self):
        return self._thr_info['src']

    def thr_op(self, std, defect):
        """'>' or '>=' for the breach check (default '>=')."""
        return self._thr_info['ops'].get((std, defect), '>=')

    def thr_unit(self, std, defect):
        return self._thr_info['units'].get((std, defect))

    def print_thresholds(self):
        if self._thr_info['json']:
            print(f"  thresholds json: {os.path.basename(self._thr_info['json'])}")
        for std in ['ca', 'irc']:
            print(f"  {std.upper():3s} thresholds: " + ", ".join(
                (f"{d} {self.thr_op(std, d)} {v}"
                 + (f" {self.thr_unit(std, d)}" if self.thr_unit(std, d) else "")
                 + f" ({self.thr_src.get((std, d), 'D2')})") if v is not None
                else f"{d} NOT IN D2 → threshold_value / breach_flag / road_condition NULL"
                for d, v in self.thr[std].items()))

    # D2 comparison column words per defect ('overall' = 'Overall Reporting Interval'); pothole has none in D2
    D2_INTERVAL_WORDS = {'roughness': ('roughness',), 'rutting': ('rut',), 'cracking': ('crack',),
                         'ravelling': ('ravel',)}

    @property
    def master_project(self):
        """{project_id, region_id, piu_id, state_id, zone_id, contractor_id, ae_ie_id} from the project master."""
        if '_master_project' not in self.__dict__:
            self.__dict__['_master_project'] = load_master_project(self)
        return self.__dict__['_master_project']

    def d2_interval(self, std, defect):
        """Reporting interval (m) from D2, CURRENT CYCLE only — the one place every interval comes from:
           sheet 'Comparison as per CA' (std CA) or 'as per IRC' (std IRC), column
           'Current Cycle | <defect> … | Reporting Interval' (defect 'overall': 'Overall Reporting Interval');
           the most common value of the column (D2's last, shorter block is ignored). No sheet / column / value
           → None. The tracker interval is never used."""
        key = (str(std).upper(), defect)
        cache = self.__dict__.setdefault('_d2_interval_cache', {})
        if key in cache:
            return cache[key]
        d2 = self.d2_irc if key[0] == 'IRC' else self.d2_ca
        out = None
        if d2 is not None and not d2.empty:
            for c in d2.columns:
                n = norm_name(c)
                if 'previous' in n or 'reporting interval' not in n:
                    continue
                hit = ('overall reporting interval' in n) if defect == 'overall' else (
                    'current cycle' in n and defect in self.D2_INTERVAL_WORDS
                    and all(w in n for w in self.D2_INTERVAL_WORDS[defect]))
                if hit:
                    v = num(d2[c]).dropna()
                    out = float(v.mode().iloc[0]) if len(v) else None
                    break
        if out is None and defect != 'overall':
            # newer D2 template: no 'Reporting Interval' columns on the comparison sheets (per-lane 'Length'
            # columns instead) -> the interval of the defect in D2 'Inputs (Thresholds)' (as bronze intervals.py)
            try:
                inp, _ = read_inputs_thresholds(self)
                iv = (inp.get((key[0].lower(), defect)) or {}).get('interval_m')
                out = float(iv) if iv else None
            except Exception:                       # noqa: BLE001 - no / unreadable sheet: stays None
                out = None
        cache[key] = out
        return out

    def reporting_interval(self, defect, std=None):
        """D2 reporting interval of the defect for a standard (default: the tracker standard of the defect)."""
        std = std or self.tracker_ctx['defect_standards'].get(defect, {}).get('standard') or 'CA'
        return self.d2_interval(std, defect)
