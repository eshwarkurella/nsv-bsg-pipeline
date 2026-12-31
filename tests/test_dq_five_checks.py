"""DQ vs D2: 5 checks (roughness / rutting value and breach, pothole area), at the interval of the D2 VALUES."""
import json
import sys
from pathlib import Path

import pandas as pd
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "silver")]
from common.project import Project  # noqa: E402
from validation import dq_checks  # noqa: E402

LANES = ["L1", "R1"]
ROUGH = [2567, 1810, 3744, 5011, 2783, 1925, 4585, 2485, 2035, 1900]             # 0-950 m: 100 m blocks
RUT50 = [3.0, 6.0, 6.0, 2.0] * 4 + [7.0, 4.0, 1.0]                              # 19 blocks of 50 m
RUT100 = [sum(RUT50[i:i + 2]) / len(RUT50[i:i + 2]) for i in range(0, 19, 2)]
NAMES = {"roughness": ("Roughness BI", "Lane Roughness BI", "Roughness"), "rutting": ("Rut Depth", "Rut Depth", "Rutting")}


def rows_50m(values):
    """D2 sheet with 50 m rows: 100 m values are in the first of their two rows only (merged cells)."""
    return values if len(values) == 19 else [values[i // 2] if i % 2 == 0 else None for i in range(19)]


def silver(values, limit, lanes=LANES):
    step = 50 if len(values) == 19 else 100
    return pd.concat([pd.DataFrame({
        "lane": l, "threshold_name": "As per CA", "metric_value": values, "roughness_bi": values,
        "start_chainage": [i * step for i in range(len(values))],
        "breach_flag": [None if limit is None else int(v > limit) for v in values]}) for l in lanes], ignore_index=True)


def run(tmp_path, rut=RUT100, flags="lane", limits=(2000, 5), tables=None, drop_sheet=False, plain=False):
    d = tmp_path / "Zone=A/Phase=1/Cycle=1/UPC=N_00001_00001_HR"
    (d / "d2/meta").mkdir(parents=True)
    (d / "d4").mkdir()
    sheet = {"Chainage | Start": [i * 50 for i in range(19)]}
    for defect, values, limit in (("roughness", ROUGH, 2000), ("rutting", rut, 5)):
        value, flag, group = NAMES[defect]
        v = rows_50m(values)
        for l in LANES:
            sheet[f"Current Cycle | {value} | {l}"] = v
            if flags == "lane":
                sheet[f"Current Cycle | {l} {flag}"] = [None if x is None else int(x > limit) for x in v]
        if flags:
            sheet[f"Current Cycle | {group} | Failing Lanes"] = ["Yes" if x is not None and x > limit else "No" for x in v]
    if plain:                                               # N/09014/01003/RJ: one header row, the first data rows in it
        sheet = {"Start | 50 | 100": sheet["Chainage | Start"], "CA Limit | 2000": [2000] * 19,
                 "L1 Lane Roughness BI | 1923.7 | 800.3": rows_50m(ROUGH), "L1 Lane Rut depth | 5.9 | 6.6": rows_50m(rut)}
    pd.DataFrame(sheet).to_csv(d / f"d2/d2_comparison_comparison_{'irc' if drop_sheet else 'ca'}.csv", index=False)
    cells = [("A5", "Defect"), ("C5", "Threshold as per CA"), ("D5", "Unit"), ("E5", "Reporting Interval")]
    for r, name, limit, unit, iv in ((6, "Roughness", limits[0], "mm/km", 100),
                                     (7, "Rut Depth", limits[1], "mm", 50 if len(rut) == 19 else 100)):
        cells += [(f"A{r}", name), (f"B{r}", ">"), (f"D{r}", unit), (f"E{r}", iv)] + ([(f"C{r}", limit)] if limit else [])
    (d / "d2/meta/d2_comparison_inputs_thresholds_cells.json").write_text(
        json.dumps({"cells": [{"cell": c, "value": v} for c, v in cells]}))
    pd.DataFrame({"Chainage (m)": [120], "Lane No.": ["L1"], "Area (in Sq m)": [0.5], "Severity": ["High"]}).to_csv(
        d / "d2/d2_comparison_potholes.csv", index=False)
    pd.DataFrame({"Chainage | Start": range(0, 950, 10), "Roughness IRI @ 10 mtr | L1": 3.0, "Roughness IRI @ 10 mtr | R1": 3.0,
                  "Rut Depth @ 10 mtr | L1": 4.0, "Rut Depth @ 10 mtr | R1": 4.0}).to_csv(
        d / "d4/d4_defect_report_data_sheet.csv", index=False)
    prj = Project(str(d), output_root=str(tmp_path / "out"))
    built = {"child_roughness_as_per_ca": silver(ROUGH, limits[0]), "child_rutting_as_per_ca": silver(rut, limits[1]),
             "master_pothole": pd.DataFrame({"start_chainage": [110], "lane": ["L1"], "area_sqm": [0.5], "severity": ["High"]}),
             **(tables or {})}
    res = dq_checks.run_dq(prj, built)
    assert list(zip(res["defect"], res["check"])) == [
        ("roughness", "value"), ("roughness", "breach"), ("rutting", "value"), ("rutting", "breach"), ("pothole", "area")]
    return res.assign(name=res["defect"] + " " + res["check"]).set_index("name")


def failed(res):
    return list(res.index[res["status"] == "FAIL"])


@pytest.mark.parametrize("flags", ["lane", "failing lanes"])
@pytest.mark.parametrize("rut, level, n", [(RUT100, "100 m", 10), (RUT50, "50 m", 19)])
def test_50_m_rows(tmp_path, flags, rut, level, n):
    r = run(tmp_path, rut, flags)
    assert (r["status"] == "PASS").all()
    assert r.loc["roughness value", ["level", "d2_rows"]].tolist() == ["100 m", 20]
    assert r.loc["rutting value", ["level", "d2_rows"]].tolist() == [level, 2 * n]
    assert r.loc["rutting breach", "d2_rows"] == (2 * n if flags == "lane" else n)


@pytest.mark.parametrize("flags", ["lane", "failing lanes"])
def test_wrong_limit_fails_the_breach_only(tmp_path, flags):
    assert failed(run(tmp_path, flags=flags, limits=(3000, 10))) == ["roughness breach", "rutting breach"]


def test_wrong_values_fail(tmp_path):
    r = run(tmp_path, tables={"child_roughness_as_per_ca": silver([v + 100 for v in ROUGH], 2100)})
    assert failed(r) == ["roughness value"] and r.loc["roughness value", "failed_lanes"] == "L1, R1"


def test_one_bad_lane_fails(tmp_path):
    r = run(tmp_path, tables={"child_rutting_as_per_ca": silver(RUT100, 5, ["L1"])})      # R1 not in silver
    assert failed(r) == ["rutting value", "rutting breach"]
    assert set(r.loc[failed(r), "failed_lanes"]) == {"R1"}


def test_no_limit_in_d2_uses_the_standard_limit(tmp_path):
    r = run(tmp_path, limits=(2000, None), tables={"child_rutting_as_per_ca": silver(RUT100, 5)})
    assert not failed(r) and "limit > 5" in r.loc["rutting breach", "note"]


def test_pothole_area(tmp_path):
    assert failed(run(tmp_path, tables={"master_pothole": pd.DataFrame(
        {"start_chainage": [110], "lane": ["L1"], "area_sqm": [0.9], "severity": ["High"]})})) == ["pothole area"]


def test_only_an_irc_sheet_is_not_run(tmp_path):
    r = run(tmp_path, drop_sheet=True)
    assert r["status"].tolist() == ["NOT RUN"] * 4 + ["PASS"]


def test_no_breach_flags_in_d2_is_not_run(tmp_path):
    assert run(tmp_path, flags=None)["status"].tolist() == ["PASS", "NOT RUN", "PASS", "NOT RUN", "PASS"]


def test_another_layout_of_the_ca_sheet_is_not_run(tmp_path):
    r = run(tmp_path, plain=True)
    assert r["status"].tolist() == ["NOT RUN"] * 4 + ["PASS"]
    assert r["note"].iloc[:4].str.startswith("different D2 layout").all()
