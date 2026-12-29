"""Do the RIS KPIs match the D2 Summary sheet? One Excel for a run of tools/extract_list.py (also while it is running).

    PIPELINE_ENV=<settings file> python tools/ris_vs_d2.py <run name>

For every survey that is built (result OK in <silver>/_dq/reports/<name>/results.csv), roughness and rutting:
  1. breached length   D2 Summary, 'Contract Agreement': Rectification lane length (km)
                       ours: ris_view_data affected_length_ca_km, open + close          same within LENGTH_KM
  2. average per lane  D2 Summary, 'Detailed Distress Summary': average of the lane (from CA)
                       ours: length-weighted average of master_<defect>_as_per_ca       same within AVERAGE_PCT
     (a lane with wrong values below the limit has 0 km of breach on both sides: only the average shows it)
Totals are compared, not blocks: a kilometre that D2 splits into pieces does not matter. Cracking is not in the RIS KPIs;
D2 'Overall' includes cracking, so it is not compared.

Result: MATCH, CHECK (see 'What differs') or NOT AVAILABLE (a file or a value is missing, nothing is concluded).
Only reads; writes ris_vs_d2.xlsx (sheets Summary and Lanes) next to results.csv in S3.
"""
import io
import json
import os
import re
import sys
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tools")]
sys.path.append(str(ROOT / "silver"))
from common.files import main_carriageway  # noqa: E402
from extract_list import Folder  # noqa: E402
from pipeline.settings import load_settings  # noqa: E402
from pipeline.stages import gold_folder  # noqa: E402
from pipeline.surveys import make_survey  # noqa: E402

LENGTH_KM = 0.1             # one 100 m block of one lane
AVERAGE_PCT = 5.0           # D2 averages its rows, long or short; ours is weighted by length: small differences are normal
DEFECTS = {"Roughness": "roughness_bi", "Rutting": "metric_value"}         # defect -> value column of the silver table


def number(v):
    """float, or None for text, blanks and Excel errors."""
    if isinstance(v, bool):
        return None
    try:
        x = float(str(v).replace(",", "").strip())
    except ValueError:
        return None
    return x if x == x and abs(x) != float("inf") else None


def read_summary(data):
    """D2 Summary cells (bronze JSON) -> (length {defect: km}, lanes {defect: {lane: (average, breached m)}}, note)."""
    grid = {}
    for c in data.get("cells", []):
        m = re.fullmatch(r"([A-Z]+)(\d+)", str(c.get("cell")))
        if m:
            grid.setdefault(int(m[2]), {})[m[1]] = c.get("value")
    text = lambda r, col="A": str(grid.get(r, {}).get(col) or "").strip().lower()
    hidden = set(data.get("hidden_rows") or [])

    tables, header, title, previous = [], {}, "", False            # tables of the current cycle under 'Contract Agreement'
    lanes, block = {}, None
    for r in sorted(grid):
        label = text(r)
        cols = {str(v).strip().lower(): col for col, v in grid[r].items() if isinstance(v, str)}
        if "roughness" in cols and "rutting" in cols:              # header row of a table
            header, previous = cols, "previous" in label
        if label in ("contract agreement", "irc"):
            title = label
        elif label.startswith("rectification lane length") and title == "contract agreement" and not previous:
            km = {d: number(grid[r].get(header.get(d.lower()))) for d in DEFECTS}
            if any(v is not None for v in km.values()):
                tables.append((r in hidden, km))
        # 'Detailed Distress Summary': one block per defect, one row per lane
        if label in ("roughness", "rutting", "cracking", "ravelling"):
            block = label.title()
        elif re.fullmatch(r"[lr]\d+", label) and block in DEFECTS:
            avg, metres = number(grid[r].get("B")), number(grid[r].get("C"))
            if avg is not None:
                lanes.setdefault(block, {})[label.upper()] = (avg, metres)
    tables = [t for h, t in tables if not h] or [t for _, t in tables]
    note = f"D2 Summary has {len(tables)} Contract Agreement tables: the first one is used" if len(tables) > 1 else ""
    return (tables[0] if tables else {}), lanes, note


def our_lanes(df, value):
    """master_<defect>_as_per_ca -> {lane: (length-weighted average, breached m)}."""
    if df is None or df.empty:
        return {}
    df = df[df["threshold_name"] != "As per IRC"]
    v, w = pd.to_numeric(df[value], errors="coerce"), pd.to_numeric(df["length_m"], errors="coerce")
    d = pd.DataFrame({"lane": df["lane"].astype(str).str.upper(), "vw": v * w, "w": w.where(v.notna()),
                      "breach": w.where(pd.to_numeric(df["breach_flag"], errors="coerce") == 1, 0.0)})
    g = d.groupby("lane").sum()
    return {lane: (r["vw"] / r["w"], r["breach"]) for lane, r in g.iterrows() if r["w"] > 0}


def compare(d2_km, d2_lanes, view, silver):
    """(summary columns, lane rows, what differs, what is missing). view: ris_view_data of the survey."""
    out, rows, differs, missing = {}, [], [], []
    for defect, value in DEFECTS.items():
        d2 = d2_km.get(defect)
        v = view[view["defect_type"] == defect] if view is not None else None
        ours = pd.to_numeric(v["affected_length_ca_km"], errors="coerce").sum(min_count=1) if v is not None else None
        ours = None if ours is None or pd.isna(ours) else float(ours)
        diff = ours - d2 if d2 is not None and ours is not None else None
        out.update({f"{defect} D2 (km)": d2, f"{defect} ours (km)": ours, f"{defect} difference (km)": diff})
        if d2 is None:
            missing.append(f"{defect}: no rectification length in the D2 Summary")
        if ours is None:
            missing.append(f"{defect}: not in ris_view_data")
        if diff is not None and abs(diff) > LENGTH_KM + 1e-6:
            differs.append(f"{defect} breached length: D2 {d2:.2f} km, ours {ours:.2f} km")

        theirs, mine = d2_lanes.get(defect, {}), our_lanes(silver.get(defect), value)
        if not theirs:
            missing.append(f"{defect}: no lane averages in the D2 Summary")
        for lane in sorted(set(theirs) | set(mine)):
            (a, am), (b, bm) = theirs.get(lane, (None, None)), mine.get(lane, (None, None))
            pct = 100 * (b - a) / a if a and b is not None else None
            if a is None or b is None:
                state = "only in ours" if a is None else "only in D2"
            else:
                state = "OK" if abs(b - a) <= AVERAGE_PCT / 100 * abs(a) + 1e-9 else "DIFFERS"
            if theirs and state != "OK":
                shown = lambda x: "none" if x is None else f"{x:.2f}" if defect == "Rutting" else f"{x:.0f}"
                differs.append(f"{defect} average {lane}: D2 {shown(a)}, ours {shown(b)}")
            rows.append({"Defect": defect, "Lane": lane, "D2 average": a, "Our average": b, "Difference (%)": pct,
                         "D2 breached (m)": am, "Our breached (m)": bm,
                         "Result": state if theirs else "no D2 average"})
    return out, rows, differs, missing


class Files:
    """Files of one survey in S3; None when there is no such file, any other S3 error stops the program."""

    def __init__(self, s3, s):
        self.s3 = s3
        self.silver, self.gold = s.silver_s3, s.get("GOLD_SURVEY_ROOT")
        # gold's own setting: set but empty = the files directly in the survey's gold folder (as push_gold reads them)
        self.latest = os.environ.get("RIS_KPI_LATEST_FOLDER", s.values.get("RIS_KPI_LATEST_FOLDER", "Latest")).strip().strip("/")
        self.bronze = (s.get("BRONZE_ROOT") or f"s3://{s.get('BUCKET', 'dhms-new-stgae')}/"
                       f"{s.get('BRONZE_PREFIX', 'DHMS/NSV/Bronze')}").rstrip("/")

    def read(self, uri):
        bucket, key = uri[len("s3://"):].split("/", 1)
        try:
            return self.s3.get_object(Bucket=bucket, Key=key)["Body"].read()
        except self.s3.exceptions.NoSuchKey:
            return None

    def summary(self, v):
        """(Summary cells of the D2 comparison workbook, note). Several workbooks: the main carriageway one, as
        silver does (more than one of those: the last name)."""
        bucket, prefix = f"{self.bronze}/{v.folder}/d2/meta/"[len("s3://"):].split("/", 1)
        names = sorted(o["Key"] for o in self.s3.list_objects_v2(Bucket=bucket, Prefix=prefix).get("Contents", [])
                       if re.search(r"summary.*cells\.json$", o["Key"].rsplit("/", 1)[-1].lower()))
        if not names:
            return None, ""
        total, names = len(names), main_carriageway(names)
        note = f"{total} D2 Summary sheets: {names[-1].rsplit('/', 1)[-1]} is used" if total > 1 else ""
        return json.loads(self.read(f"s3://{bucket}/{names[-1]}")), note

    def view(self, v):
        data = self.read("/".join(x for x in (gold_folder(self.gold, v), self.latest, "ris_view_data.csv") if x))
        if data is None:
            return None
        df = pd.read_csv(io.BytesIO(data), dtype=str)
        same = lambda col, want: df[col].fillna("").str.replace(r"\.0$", "", regex=True).str.strip() == want
        return df[same("upc", v.upc) & same("phase", v.phase) & same("cycle", v.cycle)]

    def table(self, v, defect):
        data = self.read(f"{self.silver}/{v.folder}/dlm_kpi_new/master_{defect.lower()}_as_per_ca.parquet")
        return None if data is None else pd.read_parquet(io.BytesIO(data))


def one_survey(files, v):
    cells, note = files.summary(v)
    km, lanes, more = read_summary(cells) if cells else ({}, {}, "")
    out, rows, differs, missing = compare(km, lanes, files.view(v), {d: files.table(v, d) for d in DEFECTS})
    if not cells:
        missing = ["no D2 Summary sheet in bronze"] + [m for m in missing if "D2 Summary" not in m]
    result = "CHECK" if differs else "NOT AVAILABLE" if missing else "MATCH"
    return {**out, "Result": result, "What differs": "; ".join(differs),
            "Notes": "; ".join(x for x in [*missing, note, more] if x)}, rows


def save(folder, summary, lanes):
    from openpyxl.styles import Alignment, Font, PatternFill
    colours = {"MATCH": "C6EFCE", "OK": "C6EFCE", "CHECK": "FFC7CE", "DIFFERS": "FFC7CE", "NOT AVAILABLE": "FFEB9C"}
    buf = io.BytesIO()
    with pd.ExcelWriter(buf, engine="openpyxl") as w:
        for name, df in (("Summary", summary), ("Lanes", lanes)):
            df.round(3).to_excel(w, sheet_name=name, index=False)
            ws = w.sheets[name]
            ws.freeze_panes, ws.auto_filter.ref = "B2", ws.dimensions
            for c in ws[1]:
                c.font, c.fill = Font(bold=True, color="FFFFFF"), PatternFill("solid", fgColor="1F4E78")
                c.alignment = Alignment(wrap_text=True, vertical="top")
                ws.column_dimensions[c.column_letter].width = {"UPC": 19, "What differs": 70, "Notes": 50}.get(c.value, 14)
            for row in ws.iter_rows(min_row=2):
                for c in row:
                    c.alignment = Alignment(wrap_text=True, vertical="top")
                    if c.value in colours:
                        c.fill = PatternFill("solid", fgColor=colours[c.value])
    folder.write("ris_vs_d2.xlsx", buf.getvalue())
    print(f"Saved: {folder.uri}/ris_vs_d2.xlsx")


def main(argv=None):
    import boto3
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) != 1:
        raise SystemExit("usage: python tools/ris_vs_d2.py <run name>")
    s, s3 = load_settings(), boto3.client("s3")
    if not s.get("GOLD_SURVEY_ROOT"):
        raise SystemExit("GOLD_SURVEY_ROOT is not set: set PIPELINE_ENV to the settings file that has it")
    folder, files = Folder(s3, s.silver_s3, argv[0]), Files(s3, s)
    results = folder.results()
    if not results:
        raise SystemExit(f"No results.csv in {folder.uri}")
    summary, lanes, skipped = [], [], 0
    for r in results.values():
        if r["result"] != "OK":
            skipped += 1
            continue
        v = make_survey(r["zone"], r["phase"], r["cycle"], r["upc"])
        key = {"UPC": v.upc, "Zone": v.zone, "Phase": v.phase, "Cycle": v.cycle}
        row, detail = one_survey(files, v)
        summary.append({**key, **row})
        lanes += [{**key, **d} for d in detail]
        print(f"{v.upc} P{v.phase} C{v.cycle} {row['Result']}" + (f" | {row['What differs'] or row['Notes']}"
                                                                 if row["Result"] != "MATCH" else ""), flush=True)
    if not summary:
        raise SystemExit("No survey is built yet")
    summary = pd.DataFrame(summary)
    counts = summary["Result"].value_counts()
    print(f"\n{len(summary)} surveys: " + ", ".join(f"{k} {n}" for k, n in counts.items())
          + (f" | {skipped} stopped surveys left out" if skipped else ""))
    save(folder, summary, pd.DataFrame(lanes))


if __name__ == "__main__":
    main()
