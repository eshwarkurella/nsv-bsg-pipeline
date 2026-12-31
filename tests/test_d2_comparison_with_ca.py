"""D2 with 'Sep-26 Comparison with CA @100m' in place of 'Comparison as per CA' (N/01001/12008/MH): Excel -> bronze -> silver DQ."""
import os
import subprocess
import sys
from pathlib import Path

import openpyxl
import pandas as pd
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "silver")]
from common.project import Project, comparison_with_columns  # noqa: E402
from validation import dq_checks  # noqa: E402

ROUGH = {"L1": [5356.5, 1700.0, 2100.0], "R1": [3446.5, 8649.9, 1500.0]}
RUT = {"L1": [4.2, 6.0, 11.0], "R1": [3.0, 5.7, 3.8]}
START = [69800, 69900, 70000]


def with_sheet(rough_limit, rut_limit):
    cracks = [f"{l} Crack Width in mm" for l in ROUGH]
    head = ["Expressway Number", "Start Chainage ", "End Chainage ", "Length", "Structure Details", "Remark",
            "Limitation of BI as per Concession Agreement", *[f"{l} Lane Roughness BI (in mm/km)" for l in ROUGH],
            "Limitation of Rut Depth as per Concession Agreement", *[f"{l} Rut Depth (in mm)" for l in RUT],
            "Limitation of Longitudinal Cracking", *cracks, "Limitation of Trasversal Cracking", *cracks,
            *[f"{l} Lane Roughness BI (in mm/km)" for l in ROUGH], *[f"{l} Rut Depth" for l in RUT]]       # again, further right
    return [head] + [["NE0004", s, s + 100, 100, None, None, rough_limit, *[v[i] for v in ROUGH.values()],
                      rut_limit, *[v[i] for v in RUT.values()], 12, 6.2, 5.1, 6, 4.6, 6.6, 1, 1, 0, 0] for i, s in enumerate(START)]


SUMMARY = [["Total Lane Length Surveyed", 0.6], [], [], ["Summary @ 100 m as per CA"],
           ["Distress Type", "Permissible Limit as per CA", "Total Lane Length (in km)"], ["Roughness", "1800 mm/km", 0.6]]
POTHOLES = [["Expressway Number", "Chainage", "Lane No.", "Area (in Sq m)", "Max Depth (in mm)", "Average Depth (in mm)", "Severity"],
            ["NH0004", 69893, "L1", 0.5, 28.6, 10.7, "Moderate"]]
NEW = {"Repair and Maintenance asper CA": [["S. no.", "Nature of defect"], [1, "Rutting Exceeding 10 mm"]], "Sep-26 Summary": SUMMARY,
       "Sep-26 Comparison with IRC@100m": with_sheet(2400, 10), "Sep-26 Comparison with CA @100m": with_sheet(1800, 5),
       "Sep-26 Potholes": POTHOLES, "Sep-26 Minor Depression": POTHOLES}


def bronze(tmp_path, sheets):
    """Exit code, output and d2 folder of the real bronze run on one D2 workbook."""
    raw, out = tmp_path / "raw", tmp_path / "bronze"
    folder = raw / "nsv/zone=C/phase=1/cycle=3/N-01001-12008-MH/d2"
    folder.mkdir(parents=True)
    book = openpyxl.Workbook()
    book.remove(book.active)
    for name, rows in sheets.items():
        ws = book.create_sheet(name)
        for r in rows:
            ws.append(r)
    book.save(folder / "Sep-26 Comparison Bhoj to Morbe NE-04.xlsx")
    code = ("import sys, settings, runpy; from nsv.storage import LocalStorage as S; "
            "settings.INPUT, settings.OUTPUT = S(sys.argv.pop(1)), S(sys.argv.pop(1)); from main import main; sys.exit(main(['d2']))")
    p = subprocess.run([sys.executable, "-c", code, str(raw), str(out)], cwd=ROOT / "bronze", capture_output=True, text=True,
                       encoding="utf-8", errors="replace", env={**os.environ, "PYTHONUTF8": "1"})
    return p.returncode, p.stdout + p.stderr, out


def project(tmp_path, sheets):
    code, text, out = bronze(tmp_path, sheets)
    assert code == 0, text[-3000:]
    d = out / "Zone=C/Phase=1/Cycle=3/UPC=N_01001_12008_MH"
    (d / "d4").mkdir(parents=True, exist_ok=True)
    pd.DataFrame({"Chainage | Start": range(69800, 70100, 10), **{f"Roughness IRI @ 10 mtr | {l}": 3.0 for l in ROUGH},
                  **{f"Rut Depth @ 10 mtr | {l}": 4.0 for l in RUT}}).to_csv(d / "d4/d4_defect_report_data_sheet.csv", index=False)
    return Project(str(d), output_root=str(tmp_path / "out"))


def silver(values, limit):
    return pd.concat([pd.DataFrame({"lane": l, "threshold_name": "As per CA", "metric_value": v, "roughness_bi": v,
                                    "start_chainage": START, "breach_flag": [int(x > limit) for x in v]})
                      for l, v in values.items()], ignore_index=True)


def dq(prj, rut=RUT):
    pot = pd.DataFrame({"start_chainage": [69890], "lane": ["L1"], "area_sqm": [0.5], "severity": ["Moderate"]})
    r = dq_checks.run_dq(prj, {"child_roughness_as_per_ca": silver(ROUGH, 2400), "child_rutting_as_per_ca": silver(rut, 5),
                               "master_pothole": pot})
    return r.assign(name=r["defect"] + " " + r["check"]).set_index("name")


def test_bronze_to_dq(tmp_path):
    prj = project(tmp_path, NEW)
    assert prj.d2_ca.columns.is_unique
    assert prj.d2_ca["Current Cycle | Rut Depth | L1"].astype(float).tolist() == RUT["L1"]      # the values, not the second set
    assert (prj.thr["ca"]["roughness"], prj.thr["ca"]["rutting"], prj.thr["ca"]["cracking"]) == (1800, 5, None)
    assert (prj.thr["irc"]["roughness"], prj.thr["irc"]["rutting"]) == (2400, 10)
    assert prj.data_standards["rutting"]["standard"] == "CA"
    r = dq(prj)
    assert r.loc[["roughness value", "rutting value"], "status"].tolist() == ["PASS", "PASS"]
    assert r.loc[["roughness value", "rutting value"], "d2_rows"].tolist() == [6, 6]
    assert r.loc["rutting breach", "status"] == "NOT RUN"                  # this sheet has no breach flags
    assert dq(prj, {**RUT, "R1": [3.0, 9.9, 3.8]}).loc["rutting value", ["status", "failed_lanes"]].tolist() == ["FAIL", "R1"]


def test_limits_by_hand(tmp_path, monkeypatch):
    monkeypatch.setenv("NSV_CA_LIMIT_ROUGHNESS", "2400")
    monkeypatch.setenv("NSV_CA_LIMIT_RUTTING", "10")
    prj = project(tmp_path, NEW)
    assert (prj.thr["ca"]["roughness"], prj.thr["ca"]["rutting"]) == (2400, 10)


@pytest.mark.parametrize("name", ["Comparision with CA@100m", "Oct-26 Comparison with CA@100m"])
def test_other_spellings(tmp_path, name):
    assert not project(tmp_path, {name: with_sheet(2400, 5)}).d2_ca.empty


def test_no_comparison_sheet_is_still_rejected(tmp_path):
    code, text, _ = bronze(tmp_path, {"Sep-26 Summary": SUMMARY, "Sep-26 Potholes": POTHOLES})
    assert code and "rejected_required_input" in text


def test_the_usual_sheet_wins(tmp_path):
    d = tmp_path / "p"
    (d / "d2").mkdir(parents=True), (d / "d4").mkdir()
    pd.DataFrame({"Chainage | Start": [0], "Current Cycle | Rut Depth | L1": [7]}).to_csv(d / "d2/d2_comparison_comparison_ca.csv", index=False)
    pd.DataFrame({"Start Chainage": [0], "L1 Rut Depth (in mm)": [9]}).to_csv(d / "d2/d2_comparison_with_ca.csv", index=False)
    assert Project(str(d), output_root=str(tmp_path / "out")).d2_ca["Current Cycle | Rut Depth | L1"].tolist() == [7]


def test_column_names():
    df = comparison_with_columns(pd.DataFrame(columns=["Start Chainage", "Limitation of Rut Depth", "L1 Lane Roughness BI (in mm/km)",
                                                       "R4 Rut Depth (in mm)", "L1 Crack Width in mm", "Limitation of Trasversal Cracking"]))
    assert list(df.columns) == ["Start Chainage", "Limitation of Rut Depth", "Current Cycle | Roughness BI | L1",
                                "Current Cycle | Rut Depth | R4"]
