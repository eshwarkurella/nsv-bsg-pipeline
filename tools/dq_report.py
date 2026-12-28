"""Excel report of what does not match D2, per UPC, for a run of tools/extract_list.py (also while it is running).

    PIPELINE_ENV=<settings file> python tools/dq_report.py <run name>

Reads <silver>/_dq/reports/<name>/results.csv and the dq files of every survey, writes dq_report.xlsx next to it (S3):
    Summary   one row per check that failed: lanes, matched / total blocks, where, likely reason [number of values]
    Details   every block that differs from D2
The reasons come from the numbers only: check the important ones in D2 / D4.
"""
import io
import re
import sys
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tools")]
from extract_list import Folder  # noqa: E402
from pipeline.settings import load_settings  # noqa: E402
from pipeline.surveys import make_survey  # noqa: E402

SPLIT, ZERO, SOME0 = "D2 splits this block into several rows (usually not a data error)", "Our value from D4 is 0 or almost 0: check D4 with the vendor", "D4 probably has some 0 readings, counted as 0 in our average"
MISSING, OTHER = "Block missing in our data: check D4", "Check manually"


def reason(r, split, differs):
    d, v, m = r["d2_value"], r["silver_value"], int(str(r["level"]).split()[0])
    if r["defect"] == "pothole":
        return "Pothole in D2 but not in our data" if pd.isna(v) else "Pothole area differs"
    if r["check"] == "value" and d > 0 and v < 0.1 * d: return ZERO
    if (m, r["bin_start"]) in split: return SPLIT
    if pd.isna(v): return MISSING
    if r["check"] == "breach":
        return "Value differs in the same block" if (r["defect"], r["bin_start"]) in differs else "Values match, breach differs: check the limit or D2's breach flag"
    zeros = (1 - v / d) * m / 10 if d > 0 else 0            # number of 10 m readings that are 0 (rutting = plain average)
    if r["defect"] == "rutting" and 0.5 < zeros and abs(zeros - round(zeros)) < 0.02: return SOME0
    return OTHER


def where(bins, m):
    out = []
    for b in sorted(set(bins)):
        if out and b == out[-1][1]: out[-1][1] = b + m
        else: out.append([b, b + m])
    text = [f"{a / 1000:g}-{z / 1000:g}" for a, z in out]
    return "km " + ", ".join(text[:12]) + (f" (+{len(text) - 12} more)" if len(text) > 12 else "")


def read_csv(s3, s, v, name):
    b, k = f"{s.silver_s3}/{v.folder}/dq/{name}"[5:].split("/", 1)
    try:
        return pd.read_csv(io.BytesIO(s3.get_object(Bucket=b, Key=k)["Body"].read()))
    except s3.exceptions.NoSuchKey:
        return None


def main(argv=None):
    import boto3
    from openpyxl.styles import Alignment, Font, PatternFill
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) != 1:
        raise SystemExit("usage: python tools/dq_report.py <run name>")
    s, s3, buf = load_settings(), boto3.client("s3"), io.BytesIO()
    folder = Folder(s3, s.silver_s3, argv[0])
    summary, details = [], []
    for row in folder.results().values():
        v = make_survey(row["zone"], row["phase"], row["cycle"], row["upc"])
        limits = ", ".join(f"{d} {float(x):g}" for d, x in re.findall(r"(roughness|rutting) >=? ([\d.]+)", row["ca_limits"] or ""))
        base = {"UPC": v.upc, "Zone": v.zone, "Phase": v.phase, "Cycle": v.cycle, "Status": row["dq"] or "NOT RUN", "CA limits": limits}
        add = lambda **k: summary.append({**base, **k})
        if row["result"] != "OK":
            base["Status"] = "STOPPED"; add(**{"Likely reason": row["remark"]}); continue
        q, mm = read_csv(s3, s, v, "dq_summary.csv"), read_csv(s3, s, v, "dq_mismatches.csv")
        if q is None or mm is None:
            add(**{"Likely reason": "no DQ files in S3"}); continue
        val = mm[(mm["check"] == "value")]
        dup = val.groupby(["defect", "lane", "level", "bin_start"]).size()
        split = {(int(str(k[2]).split()[0]), k[3]) for k, n in dup.items() if n > 1}
        differs = set(zip(val["defect"], val["bin_start"]))
        mm["Likely reason"] = [reason(r, split, differs) for _, r in mm.iterrows()] if len(mm) else []
        for _, r in mm.iterrows():
            details.append({"UPC": v.upc, "Phase": v.phase, "Cycle": v.cycle, "Defect": r["defect"], "Check": r["check"], "Lane": r["lane"],
                            "Block": r["level"], "Start chainage (m)": r["bin_start"], "D2 value": r["d2_value"], "Our value": r["silver_value"],
                            "Difference (ours - D2)": r["silver_value"] - r["d2_value"], "Likely reason": r["Likely reason"]})
        base["Not compared"] = "; ".join(f"{r['defect']} {r['check']}: {r['note']}" for _, r in q[q["status"] == "NOT RUN"].iterrows())
        if "CHECK LIMITS" in (row["remark"] or ""): base["CA limits"] += " (D2 has more than one: check)"
        fails = q[q["status"] == "FAIL"]
        if fails.empty:
            add(**{"Likely reason": f"{len(mm)} value(s) differ, within the 2% allowed" if len(mm) else ""})
        for _, f in fails.iterrows():
            what = f"{f['defect'].title()} {f['check']}"; counts = {l: (int(a), int(b)) for l, a, b in re.findall(r"(any lane|\b[LR]\d+) (\d+)/(\d+)", str(f["note"]))}
            bad = [x for x in str(f["failed_lanes"]).split(", ") if x in counts]
            if not bad:
                add(**{"What does not match": what, "Likely reason": f["note"]}); continue
            m = mm[(mm["check"] == f["check"]) & (mm["defect"] == f["defect"])]; groups = {}
            for lane in bad: groups.setdefault(m.loc[m["lane"] == lane, "Likely reason"].value_counts().index[0], []).append(lane)
            for _, lanes in groups.items():
                x = m[m["lane"].isin(lanes)]
                add(**{"What does not match": what, "Lanes": ", ".join(lanes), "Matched blocks": ", ".join(f"{l} {counts[l][0]}/{counts[l][1]}" for l in lanes),
                       "Where": "Whole road" if all(counts[l][0] == 0 for l in lanes) else where(x["bin_start"].astype(int), int(str(f["level"]).split()[0])),
                       "Likely reason": "; ".join(f"{k} [{n}]" for k, n in x["Likely reason"].value_counts().items())})

    S = pd.DataFrame(summary).reindex(columns=["UPC", "Zone", "Phase", "Cycle", "Status", "What does not match", "Lanes", "Matched blocks", "Where", "Likely reason", "CA limits", "Not compared"])
    D = pd.DataFrame(details, columns=["UPC", "Phase", "Cycle", "Defect", "Check", "Lane", "Block", "Start chainage (m)", "D2 value", "Our value", "Difference (ours - D2)", "Likely reason"]).round(3)
    with pd.ExcelWriter(buf, engine="openpyxl") as w:
        for name, t, widths in (("Summary", S, [19, 7, 7, 7, 11, 21, 18, 34, 44, 62, 28, 40]), ("Details", D, [19, 7, 7, 11, 9, 10, 9, 18, 12, 12, 21, 62])):
            t.to_excel(w, sheet_name=name, index=False); ws = w.sheets[name]; ws.freeze_panes = "B2"; ws.auto_filter.ref = ws.dimensions
            for i, (c, n) in enumerate(zip(ws[1], widths)):
                c.font, c.fill = Font(bold=True, color="FFFFFF"), PatternFill("solid", fgColor="1F4E78"); ws.column_dimensions[c.column_letter].width = n
            if name == "Summary":
                for r in ws.iter_rows(min_row=2):
                    for c in r: c.alignment = Alignment(wrap_text=True, vertical="top")
    one = S.drop_duplicates(["UPC", "Phase", "Cycle"])
    print("Surveys:", len(one), "|", ", ".join(f"{k} {n}" for k, n in one["Status"].value_counts().items()), f"| {len(D)} rows in Details")
    folder.write("dq_report.xlsx", buf.getvalue())
    print(f"Saved: {folder.uri}/dq_report.xlsx")


if __name__ == "__main__":
    main()
