"""
Road info for any (chainage, lane), from master_upc_project, D4 and D2:
  nh_number               → master_upc_project, else D4 Defect Report 'NH Number', else D2 Comparison
                            'NH Number' (Project.nh_number: one value for the survey)
  section_code            → master_upc_project, else NULL
  pavement_type           → D4 Data Sheet 'Flexible/Rigid (LHS / RHS)' of the 10 m containing the chainage
                            (LHS = Increasing / L lanes, RHS = Decreasing / R lanes; nearest 10 m if none
                            contains it). Flexible -> Asphalt, Rigid -> Cement Concrete.
  carriageway             → master_upc_project, else NULL
"""
from functools import cached_property

import numpy as np
import pandas as pd

from common.utils import lane_dir


# Pavement type spelling variants -> the two standard names (lower-case, trimmed key); D4 Flexible/Rigid uses it too.
# Other values (Under Maintenance, Descope, Road Block, ...) are kept as they are. tools/standardize_pavement_type.py
# applies the same map to rows already in the database.
PAVEMENT_STANDARD = {
    'ashpalt': 'Asphalt', 'aphalt': 'Asphalt', 'asphlat': 'Asphalt', 'asphalt': 'Asphalt',
    'concrete': 'Cement Concrete', 'rigid': 'Cement Concrete', 'cememt concrete': 'Cement Concrete',
    'cement concrete': 'Cement Concrete', 'cc': 'Cement Concrete', 'cemente concrete': 'Cement Concrete',
}


def standardize_pavement(s):
    """Known spelling variants -> 'Asphalt' / 'Cement Concrete'; anything else unchanged."""
    return pd.Series(s, dtype='object').map(
        lambda v: PAVEMENT_STANDARD.get(str(v).strip().lower(), v) if v is not None else None)


def dir_mask(lk, direction):
    if not direction or lk.empty or 'direction' not in lk:
        return np.ones(len(lk), bool)
    m = (lk['direction'].fillna('').str.lower() == direction.lower()).values
    return m if m.any() else np.ones(len(lk), bool)


def _sorted_interval_idx(lk, ch, direction):
    """Index into lk of the interval [start, end) containing each chainage, same direction; the nearest interval
       (by midpoint) when none contains it. For non-overlapping intervals (D4 10 m rows): searchsorted, so it
       stays fast and small for long roads."""
    ch = np.asarray(ch, float)
    if lk.empty:
        return np.full(len(ch), -1)
    sub = np.flatnonzero(dir_mask(lk, direction))
    S = lk['start'].values[sub].astype(float)
    E = lk['end'].values[sub].astype(float)
    order = np.argsort(S, kind='stable')
    S, E, sub = S[order], E[order], sub[order]
    i = np.searchsorted(S, ch, side='right') - 1
    ic = np.clip(i, 0, len(S) - 1)
    inside = (i >= 0) & (ch < E[ic])
    M = (S + E) / 2
    j = np.clip(np.searchsorted(M, ch), 1, max(len(M) - 1, 1))
    lo = np.clip(j - 1, 0, len(M) - 1)
    hi = np.clip(j, 0, len(M) - 1)
    near = np.where(np.abs(M[lo] - ch) <= np.abs(M[hi] - ch), lo, hi)
    out = sub[np.where(inside, ic, near)]
    return np.where(np.isnan(ch), -1, out)


def _take(lk, idx, col):
    if lk.empty or col not in lk:
        return np.full(len(idx), None, dtype=object)
    v = lk[col].values.astype(object)
    return np.where(idx >= 0, v[np.clip(idx, 0, None)], None)


class RoadContext:
    def __init__(self, prj):
        self.prj = prj

    @cached_property
    def pavement(self):
        # D4 Data Sheet Flexible/Rigid (LHS / RHS), already mapped to Asphalt / Cement Concrete
        return self.prj.d4_pavement

    @property
    def section_source(self):
        m = self.prj.master_project.get('section_code')
        if m:
            return f"{m} (master_upc_project)"
        return "NULL (not in master_upc_project)"

    @property
    def carriageway_source(self):
        m = self.prj.master_project.get('carriageway')
        if m:
            return f"{m} (master_upc_project)"
        return "NULL (not in master_upc_project)"

    def lookup(self, start_ch, lanes):
        """DataFrame aligned to inputs: nh_number, section_code, direction, pavement_type, carriageway."""
        q = pd.DataFrame({'ch': np.asarray(start_ch, float), 'dir': [lane_dir(l) for l in lanes]})
        u = q.drop_duplicates().reset_index(drop=True)
        parts = []
        P = self.pavement
        master = self.prj.master_project
        nh = self.prj.nh_number[0]                 # master -> D4 -> D2, one value for the survey
        if u.empty:
            return pd.DataFrame(columns=['nh_number', 'section_code', 'direction', 'pavement_type', 'carriageway'])
        for d, g in u.groupby(u['dir'].fillna(''), sort=False):
            ip = _sorted_interval_idx(P, g['ch'].values, d)
            r = g.copy()
            r['nh_number'] = nh
            # section_code / carriageway: master_upc_project, else NULL
            r['section_code'] = master.get('section_code') or None
            r['carriageway'] = master.get('carriageway') or None
            r['ctx_direction'] = _take(P, ip, 'direction')
            r['pavement_type'] = _take(P, ip, 'pavement_type')
            parts.append(r)
        u = pd.concat(parts)
        out = q.merge(u, on=['ch', 'dir'], how='left')
        out['direction'] = out['dir'].where(out['dir'].notna(), out['ctx_direction'])
        return out[['nh_number', 'section_code', 'direction', 'pavement_type', 'carriageway']].replace({np.nan: None})

